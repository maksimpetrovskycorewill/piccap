// SPDX-License-Identifier: GPL-2.0
/*
 * Expose aggregate OLED picture statistics already computed by the LG B1.
 * The sample source belongs to mdrv_ldm. This module only reads that buffer.
 */
#include <linux/err.h>
#include <linux/kallsyms.h>
#include <linux/math64.h>
#include <linux/module.h>
#include <linux/preempt.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
#include <linux/slab.h>
#include <linux/string.h>
#include <linux/uaccess.h>

#define PROC_NAME "lg_b1_histogram"
#define EDGE_PROC_NAME "lg_b1_edge_luma"
#define GROUPS 2
#define CHANNELS 3
#define ZONES_PER_GROUP 8
#define BINS 32
#define LUMA_COLUMNS 64
#define LUMA_ROWS 36

struct zone_histograms {
	u16 values[GROUPS][CHANNELS][ZONES_PER_GROUP][BINS];
};

static const struct zone_histograms *histogram_buffer;
static struct module *buffer_owner;
static struct proc_dir_entry *histogram_proc;
static struct proc_dir_entry *edge_proc;
static const u8 *luma_grid;
static const u16 *luma_width;
static const u16 *luma_height;
static const u16 *area_state;
static const u8 *ovs_phase;
static const u8 *ovs_base;
static const u32 *dma_base;
static const u32 *dma_address;

struct zone_geometry {
	u16 area[6];
	u8 phase;
	u8 base;
	s16 dma_slot;
};

static void read_geometry(struct zone_geometry *geometry)
{
	u32 origin, address;

	memset(geometry, 0, sizeof(*geometry));
	geometry->dma_slot = -1;
	if (area_state)
		probe_kernel_read(geometry->area, area_state, sizeof(geometry->area));
	if (ovs_phase)
		probe_kernel_read(&geometry->phase, ovs_phase, sizeof(geometry->phase));
	if (ovs_base)
		probe_kernel_read(&geometry->base, ovs_base, sizeof(geometry->base));
	if (dma_base && dma_address &&
	    !probe_kernel_read(&origin, dma_base, sizeof(origin)) &&
	    !probe_kernel_read(&address, dma_address, sizeof(address)) &&
	    address >= origin && address - origin < 3 * sizeof(struct zone_histograms))
		geometry->dma_slot = (address - origin) / sizeof(struct zone_histograms);
}

static int snapshot_histograms(struct zone_histograms *snapshots,
			       struct zone_geometry *geometry)
{
	struct zone_geometry before;
	int attempt, error;

	for (attempt = 0; attempt < 3; attempt++) {
		read_geometry(&before);
		error = probe_kernel_read(&snapshots[0], histogram_buffer,
					  sizeof(snapshots[0]));
		if (error)
			return error;
		error = probe_kernel_read(&snapshots[1], histogram_buffer,
					  sizeof(snapshots[1]));
		if (error)
			return error;
		read_geometry(geometry);
		if (!memcmp(&snapshots[0], &snapshots[1], sizeof(snapshots[0])) &&
		    !memcmp(&before, geometry, sizeof(before)))
			return 0;
	}
	return -EAGAIN;
}

static unsigned int summarize(const u16 *bins, u32 *count)
{
	u32 weighted = 0;
	unsigned int i;

	*count = 0;
	for (i = 0; i < BINS; i++) {
		*count += bins[i];
		weighted += i * (u32)bins[i];
	}
	if (!*count)
		return 0;
	return div_u64((u64)weighted * 255 + (*count * (BINS - 1)) / 2,
		       *count * (BINS - 1));
}

static int histogram_show(struct seq_file *output, void *unused)
{
	struct zone_histograms *snapshots;
	struct zone_geometry geometry;
	unsigned int group, zone, channel;
	int error;

	snapshots = kmalloc_array(2, sizeof(*snapshots), GFP_KERNEL);
	if (!snapshots)
		return -ENOMEM;

	error = snapshot_histograms(snapshots, &geometry);
	if (error)
		goto out;

	seq_printf(output,
		   "zone y u v samples_y samples_u samples_v; area=%u,%u,%u,%u,%u,%u phase=%u base=%u dma_slot=%d\n",
		   geometry.area[0], geometry.area[1], geometry.area[2], geometry.area[3],
		   geometry.area[4], geometry.area[5], geometry.phase, geometry.base,
		   geometry.dma_slot);
	for (group = 0; group < GROUPS; group++) {
		for (zone = 0; zone < ZONES_PER_GROUP; zone++) {
			unsigned int mean[CHANNELS];
			u32 count[CHANNELS];

			for (channel = 0; channel < CHANNELS; channel++)
				mean[channel] = summarize(
					snapshots->values[group][channel][zone],
					&count[channel]);
			seq_printf(output, "%u %u %u %u %u %u %u\n",
				   group * ZONES_PER_GROUP + zone, mean[0],
				   mean[1], mean[2], count[0], count[1], count[2]);
		}
	}
out:
	kfree(snapshots);
	return error;
}

static int histogram_open(struct inode *inode, struct file *file)
{
	return single_open(file, histogram_show, NULL);
}

static const struct file_operations histogram_operations = {
	.owner = THIS_MODULE,
	.open = histogram_open,
	.read = seq_read,
	.llseek = seq_lseek,
	.release = single_release,
};

static bool supported_luma_layout(void)
{
	u16 width, height;

	return !probe_kernel_read(&width, luma_width, sizeof(width)) &&
	       !probe_kernel_read(&height, luma_height, sizeof(height)) &&
	       width == LUMA_COLUMNS && height == LUMA_ROWS;
}

static int edge_luma_show(struct seq_file *output, void *unused)
{
	u8 (*grids)[LUMA_ROWS][LUMA_COLUMNS];
	unsigned int row, column, edge, i, sum;
	int error = -EAGAIN;

	grids = kmalloc_array(2, sizeof(*grids), GFP_KERNEL);
	if (!grids)
		return -ENOMEM;
	if (!supported_luma_layout() ||
	    probe_kernel_read(grids[0], luma_grid, sizeof(grids[0])) ||
	    probe_kernel_read(grids[1], luma_grid, sizeof(grids[1])) ||
	    memcmp(grids[0], grids[1], sizeof(grids[0])) ||
	    !supported_luma_layout())
		goto out;

	for (edge = 0; edge < 2; edge++) {
		seq_puts(output, edge ? "bottom" : "top");
		for (column = 0; column < LUMA_COLUMNS; column++) {
			sum = 0;
			for (i = 0; i < LUMA_ROWS / 4; i++) {
				row = edge ? LUMA_ROWS - 1 - i : i;
				sum += grids[0][row][column];
			}
			seq_printf(output, " %u", sum / (LUMA_ROWS / 4));
		}
		seq_putc(output, '\n');
	}
	for (edge = 0; edge < 2; edge++) {
		seq_puts(output, edge ? "right" : "left");
		for (row = 0; row < LUMA_ROWS; row++) {
			sum = 0;
			for (i = 0; i < LUMA_COLUMNS / 8; i++) {
				column = edge ? LUMA_COLUMNS - 1 - i : i;
				sum += grids[0][row][column];
			}
			seq_printf(output, " %u", sum / (LUMA_COLUMNS / 8));
		}
		seq_putc(output, '\n');
	}
	error = 0;
out:
	kfree(grids);
	return error;
}

static int edge_luma_open(struct inode *inode, struct file *file)
{
	return single_open(file, edge_luma_show, NULL);
}

static const struct file_operations edge_luma_operations = {
	.owner = THIS_MODULE,
	.open = edge_luma_open,
	.read = seq_read,
	.llseek = seq_lseek,
	.release = single_release,
};

static const void *driver_symbol(const char *name)
{
	unsigned long address = kallsyms_lookup_name(name);
	bool matches;

	if (!address)
		return NULL;
	preempt_disable();
	matches = __module_address(address) == buffer_owner;
	preempt_enable();
	return matches ? (const void *)address : NULL;
}

static int __init histogram_init(void)
{
	unsigned long address;
	struct module *owner;

	BUILD_BUG_ON(sizeof(struct zone_histograms) != 3072);
	address = kallsyms_lookup_name("mdrv_ldm:stYUVHISTInfo_status");
	if (!address)
		return -ENODEV;

	preempt_disable();
	owner = __module_address(address);
	if (owner && !strcmp(owner->name, "mdrv_ldm") && try_module_get(owner))
		buffer_owner = owner;
	preempt_enable();
	if (!buffer_owner)
		return -ENODEV;

	histogram_buffer = (const struct zone_histograms *)address;
	area_state = driver_symbol("mdrv_ldm:stYUVHISTArea");
	ovs_phase = driver_symbol("mdrv_ldm:u8OLEDOVS_cnt");
	ovs_base = driver_symbol("mdrv_ldm:s_u8OLED_base");
	dma_base = driver_symbol("mdrv_ldm:s_u32OLED_YUV_baseaddress");
	dma_address = driver_symbol("mdrv_ldm:s_u32YUVHIST_Address");
	histogram_proc = proc_create(PROC_NAME, 0400, NULL,
				     &histogram_operations);
	if (!histogram_proc) {
		module_put(buffer_owner);
		return -ENOMEM;
	}
	luma_grid = driver_symbol("mdrv_ldm:s_u8Y_Mean");
	luma_width = driver_symbol("mdrv_ldm:gu16LedWidth");
	luma_height = driver_symbol("mdrv_ldm:gu16LedHeight");
	if (luma_grid && luma_width && luma_height)
		edge_proc = proc_create(EDGE_PROC_NAME, 0400, NULL,
					&edge_luma_operations);
	return 0;
}

static void __exit histogram_exit(void)
{
	if (edge_proc)
		proc_remove(edge_proc);
	proc_remove(histogram_proc);
	module_put(buffer_owner);
}

module_init(histogram_init);
module_exit(histogram_exit);

MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Read-only zone histogram diagnostics for LG B1");
