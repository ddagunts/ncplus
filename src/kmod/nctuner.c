// SPDX-License-Identifier: GPL-2.0
/*
 * nctuner: log what LG's MediaTek driver (stock 3.0.13 kernel) does to the digital demodulator,
 * the tuner's I2C bus and the GPIOs while the TV tunes a channel. Recon only, never shipped.
 *
 * Every demodulator access goes through ICtrlBus_RiscDemRead/Write, ICtrlBus_Risc_HostWriteCmd/
 * HostReadRsp and ICtrlBus_Risc_LoadCode; every hardware I2C transfer through SIF_X_Write/Read
 * (LG's userspace tuner driver reaches them through /dev/mtal); GPIOs through GPIO_Output and
 * GPIO_Enable. The DTD_* entry points are hooked too, as markers.
 *
 * A hook replaces the function's first instruction (a push, checked) with a branch to a stub
 * here, which logs the arguments, runs the displaced instruction and the rest of the function,
 * then logs the result. Patching and unpatching run under stop_machine(). Nothing is patched at
 * insmod.
 *
 *   insmod nctuner.ko [max=65536] [markers=1] [polls=1]
 *   echo 1 > /sys/module/nctuner/parameters/on    # clear the log, patch
 *   ... tune a channel ...
 *   echo 0 > /sys/module/nctuner/parameters/on    # unpatch
 *   cat /proc/nctuner > trace.txt
 *
 *   echo "m f000d000 400" > /proc/nctuner_rd; cat /proc/nctuner_rd   # MMIO words (phys, bytes)
 *   echo "d 0 1000" > /proc/nctuner_rd; cat /proc/nctuner_rd         # demod bytes, driver's lock
 *
 * It only touches RAM: a reboot removes every trace of it.
 */
#include <linux/module.h>
#include <linux/kernel.h>
#include <linux/init.h>
#include <linux/kallsyms.h>
#include <linux/stop_machine.h>
#include <linux/proc_fs.h>
#include <linux/seq_file.h>
#include <linux/vmalloc.h>
#include <linux/slab.h>
#include <linux/hrtimer.h>
#include <linux/mutex.h>
#include <linux/sched.h>
#include <linux/delay.h>
#include <linux/io.h>
#include <linux/uaccess.h>
#include <linux/atomic.h>
#include <linux/smp.h>
#include <asm/cacheflush.h>

/* What a hook records besides the raw arguments. */
enum kind {
	K_RAW,		/* markers: 4 register + 4 stack words, result */
	K_DEMRD,	/* (ctx, reg, buf, len): bytes read */
	K_DEMWR,	/* (ctx, reg, buf, len): bytes written */
	K_CMD,		/* (ctx, off, u32 cmd[2], x) */
	K_RSP,		/* (ctx, off, u32 rsp[2], x) */
	K_LOAD,		/* (ctx, addr, buf, len): the first 32 bytes */
	K_SIFWR,	/* (ch, div, dev, nsub, sub, buf, len) */
	K_SIFRD,
	K_GPIO,		/* (num, int *set) */
	K_GPIOV,	/* (num, val) */
};

struct hook {
	const char *fn;
	u8 kind;
	u8 poll;	/* a status poll: logged only with polls=1 */
	u8 marker;
	u32 *pc;
	u32 insn;
	bool ok, patched;
};

static struct hook hooks[] = {
	{ "ICtrlBus_RiscDemRead",	K_DEMRD },
	{ "ICtrlBus_RiscDemWrite",	K_DEMWR },
	{ "ICtrlBus_Risc_HostWriteCmd",	K_CMD },
	{ "ICtrlBus_Risc_HostReadRsp",	K_RSP },
	{ "ICtrlBus_Risc_LoadCode",	K_LOAD },
	{ "SIF_X_Write",		K_SIFWR },
	{ "SIF_X_Read",			K_SIFRD },
	{ "SIF_X_Write_SpecialDemod",	K_SIFWR },
	{ "SIFSW_X_Read",		K_RAW },
	{ "SIFSW_X_Write",		K_RAW },
	{ "GPIO_Output",		K_GPIO },
	{ "GPIO_Enable",		K_GPIO },
	{ "GPIO_SetOut",		K_GPIOV },
	{ "DTD_Initialize",		K_RAW, 0, 1 },
	{ "DTD_Init",			K_RAW, 0, 1 },
	{ "DTD_TunerOpen",		K_RAW, 0, 1 },
	{ "DTD_TunerClose",		K_RAW, 0, 1 },
	{ "DTD_TunerAcq",		K_RAW, 0, 1 },
	{ "DTD_Acquire",		K_RAW, 0, 1 },
	{ "DTD_AcqEnd",			K_RAW, 0, 1 },
	{ "DTD_Tune",			K_RAW, 0, 1 },
	{ "DTD_SetFreq",		K_RAW, 0, 1 },
	{ "DTD_SetIF",			K_RAW, 0, 1 },
	{ "DTD_SetTunerPara",		K_RAW, 0, 1 },
	{ "DTD_ResetDemod",		K_RAW, 0, 1 },
	{ "DTD_Connect",		K_RAW, 0, 1 },
	{ "DTD_DisConnect",		K_RAW, 0, 1 },
	{ "DTD_Sleep",			K_RAW, 0, 1 },
	{ "DTD_Wakeup",			K_RAW, 0, 1 },
	{ "DTD_SetTsMode",		K_RAW, 0, 1 },
	{ "DTD_SetTsFmt",		K_RAW, 0, 1 },
	{ "DTD_SetTsOutFmt",		K_RAW, 0, 1 },
	{ "DTD_SetTSDirectOut",		K_RAW, 0, 1 },
	{ "DTD_SetSpcPolarity",		K_RAW, 0, 1 },
	{ "DTD_TunerBypassI2C",		K_RAW, 0, 1 },
	{ "DTD_TunerDisc",		K_RAW, 0, 1 },
	{ "DTD_GetSync",		K_RAW, 1, 1 },
	{ "DTD_TunerGetSync",		K_RAW, 1, 1 },
	{ "DTD_UpdateInfo",		K_RAW, 1, 1 },
	{ "TunerBypassI2C",		K_RAW, 0, 1 },
	{ "TunerOpen",			K_RAW, 0, 1 },
};
#define NHOOK ARRAY_SIZE(hooks)

static int max = 65536;
module_param(max, int, 0444);
MODULE_PARM_DESC(max, "log entries (1024..1048576)");
static bool markers = 1;
module_param(markers, bool, 0644);
MODULE_PARM_DESC(markers, "hook the DTD_* entry points too");
static bool polls = 1;
module_param(polls, bool, 0644);
MODULE_PARM_DESC(polls, "log the status polls (DTD_GetSync, ...)");

#define NDATA 32
struct ent {
	u32 us;
	u8 hook, cpu, done, n;		/* n: bytes in data */
	u32 pid;
	u32 a[8];			/* r0-r3, then the caller's first 4 stack words */
	u32 ret;
	u8 data[NDATA];
};

static struct ent *ents;
static atomic_t head = ATOMIC_INIT(0);
static atomic_t lost = ATOMIC_INIT(0);
static atomic_t inside = ATOMIC_INIT(0);
static atomic_t quiet = ATOMIC_INIT(0);	/* our own /proc/nctuner_rd calls */
static ktime_t t0;
static bool patched;
static struct module *target;
static DEFINE_MUTEX(lock);

/* Stubs: hook i's first instruction branches to nct_entry + 8 * i. */
extern u32 nct_entry[];
extern u32 nct_tramp[];		/* 4 words per hook: displaced insn, ldr pc, .word, pad */
asm(
"	.text\n"
"	.arm\n"
"	.align	3\n"
"	.globl	nct_entry\n"
"nct_entry:\n"
"	.rept	64\n"
"	mov	ip, #(. - nct_entry) / 8\n"
"	b	nct_common\n"
"	.endr\n"
"nct_common:\n"
"	push	{r0-r5, ip, lr}\n"	/* F: r0-r3, r4, r5, index, lr; F[8..] the caller's stack */
"	mov	r4, sp\n"
"	sub	sp, sp, #16\n"		/* the callee's stack arguments, copied: 48 bytes, aligned */
"	ldr	r0, [r4, #32]\n"
"	str	r0, [sp]\n"
"	ldr	r0, [r4, #36]\n"
"	str	r0, [sp, #4]\n"
"	ldr	r0, [r4, #40]\n"
"	str	r0, [sp, #8]\n"
"	ldr	r0, [r4, #44]\n"
"	str	r0, [sp, #12]\n"
"	mov	r0, r4\n"
"	bl	nct_pre\n"
"	mov	r5, r0\n"		/* log slot, or -1 */
"	ldm	r4, {r0-r3}\n"
"	ldr	ip, [r4, #24]\n"
"	ldr	lr, =nct_tramp\n"
"	add	ip, lr, ip, lsl #4\n"
"	blx	ip\n"
"	str	r0, [sp]\n"
"	str	r1, [sp, #4]\n"
"	mov	r2, r0\n"
"	mov	r1, r5\n"
"	mov	r0, r4\n"
"	bl	nct_post\n"
"	ldr	r0, [sp]\n"
"	ldr	r1, [sp, #4]\n"
"	add	sp, sp, #32\n"		/* scratch, r0-r3 */
"	pop	{r4, r5}\n"
"	ldr	lr, [sp, #4]\n"
"	add	sp, sp, #8\n"
"	bx	lr\n"
"	.ltorg\n"
"	.align	4\n"
"	.globl	nct_tramp\n"
"nct_tramp:\n"
"	.rept	64\n"
"	.word	0xe7f000f0\n"		/* the displaced instruction goes here (udf until then) */
"	ldr	pc, [pc, #-4]\n"
"	.word	0\n"			/* the function + 4 */
"	.word	0\n"
"	.endr\n"
"	.globl	nct_tramp_end\n"
"nct_tramp_end:\n"
);

static void copy_in(struct ent *e, u32 ptr, u32 len)
{
	if (len > NDATA)
		len = NDATA;
	if (!ptr || probe_kernel_read(e->data, (void *)ptr, len))
		len = 0;
	e->n = len;
}

asmlinkage int nct_pre(u32 *f)
{
	struct hook *h;
	struct ent *e;
	int i = f[6], n;

	atomic_inc(&inside);
	if (i >= NHOOK)
		return -1;
	h = &hooks[i];
	if (atomic_read(&quiet) || (h->poll && !polls))
		return -1;
	n = atomic_read(&head) < max ? atomic_inc_return(&head) - 1 : max;
	if (n >= max) {
		atomic_inc(&lost);
		return -1;
	}
	e = &ents[n];
	e->us = (u32)ktime_to_us(ktime_sub(ktime_get(), t0));
	e->hook = i;
	e->cpu = smp_processor_id();
	e->pid = current->pid;
	memcpy(e->a, f, 4 * sizeof(u32));
	memcpy(e->a + 4, f + 8, 4 * sizeof(u32));
	switch (h->kind) {
	case K_DEMWR:
		copy_in(e, f[2], f[3] & 0xffff);
		break;
	case K_CMD:
		copy_in(e, f[2], 8);
		break;
	case K_LOAD:
		copy_in(e, f[2], NDATA);
		break;
	case K_SIFWR:
		copy_in(e, f[9], f[10] & 0xffff);
		break;
	case K_GPIO:
		copy_in(e, f[1], 4);
		break;
	}
	return n;
}

asmlinkage void nct_post(u32 *f, int n, u32 ret)
{
	struct ent *e;

	if (n >= 0) {
		e = &ents[n];
		e->ret = ret;
		switch (hooks[e->hook].kind) {
		case K_DEMRD:
			copy_in(e, f[2], f[3] & 0xffff);
			break;
		case K_RSP:
			copy_in(e, f[2], 8);
			break;
		case K_SIFRD:
			copy_in(e, f[9], f[10] & 0xffff);
			break;
		}
		smp_wmb();
		e->done = 1;
	}
	atomic_dec(&inside);
}

static void put_insn(u32 *pc, u32 insn)
{
	*(volatile u32 *)pc = insn;
	flush_icache_range((unsigned long)pc, (unsigned long)(pc + 1));
}

static u32 branch(u32 *from, u32 *to)
{
	return 0xea000000 | ((((long)to - (long)from - 8) >> 2) & 0xffffff);
}

static int nct_patch(void *arg)
{
	bool on = *(bool *)arg;
	int i;

	for (i = 0; i < NHOOK; i++) {
		struct hook *h = &hooks[i];

		if (!h->ok || (h->marker && !markers))
			continue;
		if (on && !h->patched) {
			put_insn(h->pc, branch(h->pc, &nct_entry[2 * i]));
			h->patched = true;
		} else if (!on && h->patched) {
			put_insn(h->pc, h->insn);
			h->patched = false;
		}
	}
	return 0;
}

static int nct_set(bool on)
{
	int ret, i;

	mutex_lock(&lock);
	if (on == patched) {
		mutex_unlock(&lock);
		return 0;
	}
	if (on) {
		atomic_set(&head, 0);
		atomic_set(&lost, 0);
		memset(ents, 0, max * sizeof(*ents));
		t0 = ktime_get();
	}
	ret = stop_machine(nct_patch, &on, NULL);
	if (!ret)
		patched = on;
	mutex_unlock(&lock);
	if (!on)	/* let calls that are inside a hook leave it */
		for (i = 0; i < 500 && atomic_read(&inside); i++)
			msleep(10);
	return ret;
}

static int on_set(const char *val, const struct kernel_param *kp)
{
	bool on;
	int ret = strtobool(val, &on);

	return ret ? ret : nct_set(on);
}

static int on_get(char *buf, const struct kernel_param *kp)
{
	return sprintf(buf, "%d", patched);
}

static struct kernel_param_ops on_ops = { .set = on_set, .get = on_get };
module_param_cb(on, &on_ops, NULL, 0644);
MODULE_PARM_DESC(on, "1: clear the log and patch, 0: unpatch");

/*
 * echo <ctx> > dtdinit: run the driver's DTD_Init(ctx) (wake-up, firmware load) and
 * vConfigHostIf(ctx) again, so the hooks see the one-time init. ctx is the first argument of the
 * DTD_* calls in the log; DTD_Initialize stored it at ctx + 0x6c, which is checked.
 */
static int dtdinit_set(const char *val, const struct kernel_param *kp)
{
	int (*p_init)(void *) = (void *)kallsyms_lookup_name("DTD_Init");
	void (*p_hostif)(void *) = (void *)kallsyms_lookup_name("vConfigHostIf");
	unsigned long ctx;
	u32 self;
	int ret;

	if (strict_strtoul(val, 16, &ctx) || ctx < PAGE_OFFSET || (ctx & 3))
		return -EINVAL;
	if (!p_init || !p_hostif)
		return -ENOENT;
	if (probe_kernel_read(&self, (void *)(ctx + 0x6c), 4) || self != ctx)
		return -EINVAL;
	printk(KERN_INFO "nctuner: DTD_Init(%lx)\n", ctx);
	ret = p_init((void *)ctx);
	p_hostif((void *)ctx);
	printk(KERN_INFO "nctuner: DTD_Init returned %d\n", ret);
	return 0;
}

static struct kernel_param_ops dtdinit_ops = { .set = dtdinit_set };
module_param_cb(dtdinit, &dtdinit_ops, NULL, 0200);
MODULE_PARM_DESC(dtdinit, "run DTD_Init on this demod context (hex)");

/* /proc/nctuner */
static void *lg_start(struct seq_file *m, loff_t *pos)
{
	int n = min(atomic_read(&head), max);

	if (*pos == 0) {
		int i;

		seq_printf(m, "# nctuner: %d entries, %d lost, patched %d\n", n, atomic_read(&lost), patched);
		for (i = 0; i < NHOOK; i++)
			if (hooks[i].ok)
				seq_printf(m, "# hook %d %s %p\n", i, hooks[i].fn, hooks[i].pc);
	}
	return *pos < n ? &ents[*pos] : NULL;
}

static void *lg_next(struct seq_file *m, void *v, loff_t *pos)
{
	++*pos;
	return lg_start(m, pos);
}

static void lg_stop(struct seq_file *m, void *v) { }

static int lg_show(struct seq_file *m, void *v)
{
	struct ent *e = v;
	int i;

	smp_rmb();
	seq_printf(m, "%u %u %u %s", e->us, e->cpu, e->pid, hooks[e->hook].fn);
	for (i = 0; i < 8; i++)
		seq_printf(m, " %x", e->a[i]);
	seq_printf(m, " = %x%s", e->ret, e->done ? "" : "?");
	if (e->n) {
		seq_puts(m, " :");
		for (i = 0; i < e->n; i++)
			seq_printf(m, " %02x", e->data[i]);
	}
	seq_putc(m, '\n');
	return 0;
}

static const struct seq_operations lg_ops = {
	.start = lg_start, .next = lg_next, .stop = lg_stop, .show = lg_show,
};

static int lg_open(struct inode *inode, struct file *file)
{
	return seq_open(file, &lg_ops);
}

static const struct file_operations lg_fops = {
	.owner = THIS_MODULE, .open = lg_open, .read = seq_read,
	.llseek = seq_lseek, .release = seq_release,
};

/* /proc/nctuner_rd: "m <phys> <bytes>" reads MMIO words, "d <reg> <bytes>" demod bytes. */
static int (*p_demrd)(void *ctx, u32 reg, u8 *buf, u32 len);
static void *p_dtdreg;		/* &pu4DTD_Reg: the driver's context argument */
static char rd_mode;
static u32 rd_addr, rd_len;

static int rd_show(struct seq_file *m, void *v)
{
	u32 i;

	if (rd_mode == 'm') {
		void __iomem *p = ioremap(rd_addr, rd_len);

		if (!p)
			return -ENOMEM;
		for (i = 0; i < rd_len; i += 4) {
			if (i % 16 == 0)
				seq_printf(m, "%s%08x:", i ? "\n" : "", rd_addr + i);
			seq_printf(m, " %08x", readl(p + i));
		}
		seq_putc(m, '\n');
		iounmap(p);
	} else if (rd_mode == 'd') {
		u8 b[16];

		for (i = 0; i < rd_len; i += 16) {
			int j, n = min_t(u32, 16, rd_len - i);

			atomic_inc(&quiet);
			p_demrd(p_dtdreg, rd_addr + i, b, n);
			atomic_dec(&quiet);
			seq_printf(m, "%03x:", rd_addr + i);
			for (j = 0; j < n; j++)
				seq_printf(m, " %02x", b[j]);
			seq_putc(m, '\n');
		}
	}
	return 0;
}

static int rd_open(struct inode *inode, struct file *file)
{
	return single_open(file, rd_show, NULL);
}

static ssize_t rd_write(struct file *file, const char __user *ubuf, size_t len, loff_t *off)
{
	char buf[64], mode;
	u32 a, n;

	if (len >= sizeof(buf) || copy_from_user(buf, ubuf, len))
		return -EINVAL;
	buf[len] = 0;
	if (sscanf(buf, "%c %x %x", &mode, &a, &n) != 3 || !n || n > 0x10000)
		return -EINVAL;
	if (mode == 'm' && ((a & 3) || (n & 3) || a < 0xf0000000))
		return -EINVAL;
	if (mode == 'd' && (!p_demrd || !p_dtdreg || a + n > 0x1000))
		return -EINVAL;
	if (mode != 'm' && mode != 'd')
		return -EINVAL;
	rd_mode = mode;
	rd_addr = a;
	rd_len = n;
	return len;
}

static const struct file_operations rd_fops = {
	.owner = THIS_MODULE, .open = rd_open, .read = seq_read, .write = rd_write,
	.llseek = seq_lseek, .release = single_release,
};

static int __init nctuner_init(void)
{
	extern u32 nct_tramp_end[];
	struct module *mod;
	unsigned long a;
	int i, nok = 0;

	if (max < 1024 || max > 1048576)
		return -EINVAL;
	if (NHOOK > 64 || nct_tramp_end - nct_tramp != 4 * 64)
		return -EINVAL;
	for (i = 0; i < NHOOK; i++) {
		struct hook *h = &hooks[i];
		long d;

		a = kallsyms_lookup_name(h->fn);
		if (!a || (a & 3)) {
			printk(KERN_WARNING "nctuner: %s not found, skipped\n", h->fn);
			continue;
		}
		preempt_disable();
		mod = __module_text_address(a);
		preempt_enable();
		if (!mod || (target && mod != target)) {
			printk(KERN_WARNING "nctuner: %s is not in the driver module, skipped\n", h->fn);
			continue;
		}
		h->pc = (u32 *)a;
		h->insn = *h->pc;
		/* only a push without pc: stmdb sp!, {...} */
		if ((h->insn & 0xffff0000) != 0xe92d0000 || (h->insn & 0x8000)) {
			printk(KERN_WARNING "nctuner: %s starts with %08x, not a push, skipped\n",
			       h->fn, h->insn);
			continue;
		}
		d = (long)&nct_entry[2 * i] - (long)h->pc - 8;
		if (d < -(32 << 20) || d >= (32 << 20)) {
			printk(KERN_WARNING "nctuner: %s out of branch range, skipped\n", h->fn);
			continue;
		}
		target = mod;
		put_insn(&nct_tramp[4 * i], h->insn);
		nct_tramp[4 * i + 2] = (u32)(h->pc + 1);
		flush_icache_range((unsigned long)&nct_tramp[4 * i], (unsigned long)&nct_tramp[4 * i + 4]);
		h->ok = true;
		nok++;
	}
	if (!target)
		return -ENOENT;
	p_demrd = (void *)kallsyms_lookup_name("ICtrlBus_RiscDemRead");
	p_dtdreg = (void *)kallsyms_lookup_name("pu4DTD_Reg");
	if (!try_module_get(target))
		return -ENODEV;
	ents = vzalloc(max * sizeof(*ents));
	if (!ents) {
		module_put(target);
		return -ENOMEM;
	}
	if (!proc_create("nctuner", 0400, NULL, &lg_fops) ||
	    !proc_create("nctuner_rd", 0600, NULL, &rd_fops)) {
		remove_proc_entry("nctuner", NULL);
		vfree(ents);
		module_put(target);
		return -ENOMEM;
	}
	printk(KERN_INFO "nctuner: %d of %zu hooks ready in %s (ucCodeImage_98 at %lx), not patched\n",
	       nok, NHOOK, target->name, kallsyms_lookup_name("ucCodeImage_98"));
	return 0;
}

static void __exit nctuner_exit(void)
{
	int i;

	nct_set(false);
	for (i = 0; atomic_read(&inside); i++) {	/* our text must outlive every call in a hook */
		if (i % 500 == 0)
			printk(KERN_WARNING "nctuner: %d calls still inside a hook\n", atomic_read(&inside));
		msleep(10);
	}
	msleep(200);
	remove_proc_entry("nctuner_rd", NULL);
	remove_proc_entry("nctuner", NULL);
	vfree(ents);
	module_put(target);
}

module_init(nctuner_init);
module_exit(nctuner_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("Demodulator, tuner I2C and GPIO trace of the MediaTek TV driver");
