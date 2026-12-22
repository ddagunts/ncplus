/*
 * ncdmx: recon for the stock kernel. Runs LG's own demux "demod data capture"
 * (_DMX_DemodDataCapture, dtv_driver_adpt.ko) into a buffer from LG's allocator, and
 * shows the demux registers and the captured bytes:
 *   /proc/ncdmx       registers 0xf0017000..+0x80 and the capture pointers
 *   /proc/ncdmx_data  the buffer from its start to the write pointer
 * Loading starts the capture; unloading stops it. RAM only, nothing persistent.
 */
#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/init.h>
#include <linux/kallsyms.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
#include <linux/io.h>
#include <linux/uaccess.h>
#include <asm/cacheflush.h>

static unsigned int size = 1 << 20, thr = 0x10000, start = 1;
module_param(size, uint, 0444);
module_param(thr, uint, 0444);
module_param(start, uint, 0444);

static int (*p_cap)(int, void *, unsigned int, unsigned int);
static unsigned int (*p_alloc)(unsigned int, unsigned int);
static void *(*p_virt)(unsigned int);
static void (*p_inval)(void *, unsigned int);
static void __iomem *dmx;
static unsigned int phys;
static void *virt;

static int regs_show(struct seq_file *s, void *v)
{
	int o;

	for (o = 0; o < 0x80; o += 16)
		seq_printf(s, "%03x: %08x %08x %08x %08x\n", o, readl(dmx + o), readl(dmx + o + 4),
			   readl(dmx + o + 8), readl(dmx + o + 12));
	seq_printf(s, "434: %08x  buf phys %08x virt %p size %x\n", readl(dmx + 0x434), phys, virt, size);
	return 0;
}
static int regs_open(struct inode *i, struct file *f) { return single_open(f, regs_show, NULL); }
static const struct file_operations regs_fops = {
	.open = regs_open, .read = seq_read, .llseek = seq_lseek, .release = single_release,
};

static ssize_t data_read(struct file *f, char __user *ub, size_t len, loff_t *pos)
{
	unsigned int wp = readl(dmx + 0x68), n;

	if (!virt || wp < phys || wp > phys + size)
		return 0;
	n = wp - phys;
	if (*pos >= n)
		return 0;
	if (len > n - *pos)
		len = n - *pos;
	p_inval(virt, size);
	if (copy_to_user(ub, virt + *pos, len))
		return -EFAULT;
	*pos += len;
	return len;
}
static const struct file_operations data_fops = { .read = data_read };

static int __init ncdmx_init(void)
{
	p_cap = (void *)kallsyms_lookup_name("_DMX_DemodDataCapture");
	p_alloc = (void *)kallsyms_lookup_name("BSP_AllocAlignedDmaMemory");
	p_virt = (void *)kallsyms_lookup_name("VIRTUAL");
	p_inval = (void *)kallsyms_lookup_name("HalInvalidateDCacheMultipleLine");
	if (!p_cap || !p_alloc || !p_virt || !p_inval) {
		printk(KERN_ERR "ncdmx: LG symbols missing\n");
		return -ENOENT;
	}
	dmx = ioremap(0xf0017000, 0x1000);
	if (!dmx)
		return -ENOMEM;
	phys = p_alloc(size, 32);
	virt = phys ? p_virt(phys) : NULL;
	if (!virt) {
		iounmap(dmx);
		return -ENOMEM;
	}
	memset(virt, 0, size);
	__cpuc_flush_dcache_area(virt, size);
	if (start)
		printk(KERN_INFO "ncdmx: capture into %08x (%u bytes): %d\n", phys, size,
		       p_cap(1, virt, size, thr));
	proc_create("ncdmx", 0400, NULL, &regs_fops);
	proc_create("ncdmx_data", 0400, NULL, &data_fops);
	return 0;
}

static void __exit ncdmx_exit(void)
{
	remove_proc_entry("ncdmx", NULL);
	remove_proc_entry("ncdmx_data", NULL);
	if (start)
		p_cap(0, NULL, 0, 0);
	iounmap(dmx);	/* the buffer is LG's (leaked: 1 MB until reboot) */
}
module_init(ncdmx_init);
module_exit(ncdmx_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Recon: LG's demux capture on the stock kernel");
