// SPDX-License-Identifier: GPL-2.0-only
/*
 * MediaTek MT5398 internal digital demodulator ("DTD", LG NetCast TVs): ATSC 8VSB.
 *
 * The demodulator is a block of the SoC at 0xf002b000 with a small RISC core that runs
 * MediaTek firmware (32 KB, ucCodeImage_98 in LG's dtv_driver_adpt.ko, requested here as
 * "mediatek/mt5398-dtd.bin"; ncplus's fire.sh copies it out of the TV's own module). The host
 * talks to it through:
 *   - byte registers: the byte-enable mask goes to +0x4b4 (bits 19:16), then the word at
 *     reg & ~3 is read or written (LG's ICtrlBus_RiscDemRead/Write);
 *   - the code port: +0x4b4 = 0x8001000a, then 32-bit words to +0x4b0 (auto-increment),
 *     +0x4bc bit 4 set while it is busy (ICtrlBus_Risc_LoadCode);
 *   - a mailbox: an 8-byte command to +0x4c0/+0x4c4, byte 7 the command, +0x4bc bit 6 set
 *     until the firmware took it; the reply is at +0x4c8/+0x4cc with the command in byte 7
 *     (+0x4bc bit 10, write 1 to clear, flags it under LG's software).
 * Everything below was taken from a trace of LG's driver locking a channel (FINDINGS:
 * "Tuner"); command contents are replayed as LG sent them.
 *
 * The tuner is a Silicon Labs Si2158 at 0x60 on SIF bus 3 (the PDWNC I2C master), driven by
 * the si2157 driver (warm: LG's boot loaded its firmware). Its IF output 1 feeds the
 * demodulator; two properties are then set as LG has them, which si2157 can't (see
 * dtd_set_frontend()).
 *
 * The transport stream goes to the SoC's demux (0xf0017000, the "mediatek,demux" node;
 * mt5398-dmx switched off what LG left running). Packets only leave it through the demux's
 * per-PID processor, so each PID a feed asks for gets an entry of its own, set up as LG's
 * _DMX_SetPid does for raw TS (type 0x47): enabled in the PID index table at +0xc00 with
 * flags 0x4120, its processor entry at +0x2000 + 96 * i pointing at a ring of whole packets,
 * which the processor fills (write pointer +0x20) while the host moves the read pointer
 * (+0x24). A pending demux interrupt holds the processor, and there is no interrupt
 * handler, so a work item polls every tick: it acknowledges the interrupts as LG's
 * _DmxIrqHandler does and hands new packets to the software demux, which does the section
 * and PES filtering. A request for the whole stream (PID 0x2000) can't be served.
 */

#include <linux/delay.h>
#include <linux/dma-mapping.h>
#include <linux/firmware.h>
#include <linux/i2c.h>
#include <linux/io.h>
#include <linux/iopoll.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/of_address.h>
#include <linux/platform_device.h>
#include <linux/unaligned.h>
#include <linux/workqueue.h>

#include <media/dmxdev.h>
#include <media/dvb_demux.h>
#include <media/dvb_frontend.h>
#include <media/dvbdev.h>

#include "../../../tuners/si2157.h"

#define DTD_FIRMWARE	"mediatek/mt5398-dtd.bin"
#define DTD_FW_SIZE	0x8000

#define DTD_LOAD_DATA	0x4b0
#define DTD_MASK	0x4b4
#define  MASK_LOAD	0x8001000a	/* code port, as LG's s4LoadCode() passes 0x28 */
#define DTD_STATUS	0x4bc
#define  STATUS_LOAD_BUSY	BIT(4)
#define  STATUS_CMD_BUSY	BIT(6)
#define  STATUS_RSP_READY	BIT(10)	/* write 1 to clear */
#define DTD_CMD		0x4c0
#define DTD_RSP		0x4c8

/* registers (bytes) */
#define DTD_CTRL	0x000	/* RISC control/state */
#define DTD_CHIP	0x0d9	/* bits 7:5 = 1 */

/*
 * The demodulator's analog front end (the IF ADC), in the analog block at 0xf0061000 (reg 1).
 * LG powers it up when it first shows Live TV and leaves it on: until then, as after a power-on
 * straight into an HDMI input, these bits are set, the demodulator gets no IF and its AGC runs
 * to the top (status byte 0 climbs to 0xf0) without a carrier. Cleared, as LG leaves them.
 */
#define AFE_ADC0	0x400	/* bit 0 set: off (0x00aaa883 off, 0x00aaa882 on) */
#define AFE_ADC1	0x500	/* bits 2:1 set: off (0x106 off, 0x100 on) */

/* demux (mediatek,demux) */
#define DMX_PID(i)	(0xc00 + 4 * (i))	/* PID index table */
#define  PID_ENABLE	BIT(31)
#define  PID_RAW	0x4120			/* to the processor, as LG's raw TS entries */
#define DMX_UP(i)	(0x2000 + 96 * (i))	/* per-PID processor entries */
#define  UP_TYPE	0x00
#define   TYPE_RAW	0x57			/* LG's 0x47 with bit 4 (processor on) */
#define  UP_MASK	0x10
#define  UP_START	0x14
#define  UP_END		0x18			/* last byte */
#define  UP_PKT		0x1c
#define  UP_WP		0x20
#define  UP_RP		0x24
#define  UP_HSTART	0x28			/* PES header ring, unused for raw TS */
#define  UP_HEND	0x2c
#define DMX_SIZE	0x3000

#define TS_PKT		188
#define RING_PKTS	2048			/* 385024 bytes: 150 ms at 19.4 Mbit/s */
#define RING_SIZE	(RING_PKTS * TS_PKT)
#define HDR_SIZE	0x2000
#define BUF_SIZE	PAGE_ALIGN(RING_SIZE + HDR_SIZE)
#define NUM_PIDS	16

/* demux interrupt status words acknowledged by writing back what they read (_DmxIrqHandler) */
static const u16 dmx_acks[] = { 0x140, 0x160, 0x164, 0x180, 0x1c0, 0x1c4, 0x2d4 };

/* firmware commands (byte 7) */
#define CMD_SET_VARS	0x37
#define CMD_STATUS	0x20

DVB_DEFINE_MOD_OPT_ADAPTER_NR(adapter_nr);

static unsigned int if_khz = 6000;
module_param(if_khz, uint, 0644);
MODULE_PARM_DESC(if_khz, "tuner IF in kHz, LG's 6000 by default (0: si2157's own, 3250)");
static bool verbose;
module_param(verbose, bool, 0644);
MODULE_PARM_DESC(verbose, "log every status reply");

struct dtd_pid {
	u16 pid;
	unsigned int users;
	void *buf;
	dma_addr_t dma;
	u32 rp;
};

struct dtd {
	struct device *dev;
	void __iomem *base;
	void __iomem *afe;		/* the analog block, or NULL */
	struct mutex lock;		/* the registers and the mailbox */
	bool booted;

	struct dvb_adapter adap;
	struct dvb_frontend fe;
	struct dvb_demux demux;
	struct dmxdev dmxdev;
	struct i2c_adapter *tuner_i2c;
	struct i2c_client *tuner;

	void __iomem *dmx;
	struct mutex pid_lock;		/* pids[] */
	struct dtd_pid pids[NUM_PIDS];
	unsigned int active;
	struct delayed_work poll;
	bool warned;
};

static u8 dtd_rb(struct dtd *d, u32 reg)
{
	u32 s = reg & 3;

	writel(BIT(16 + s), d->base + DTD_MASK);
	return readl(d->base + (reg & ~3)) >> (8 * s);
}

static void dtd_wb(struct dtd *d, u32 reg, u8 val)
{
	u32 s = reg & 3;

	writel(BIT(16 + s), d->base + DTD_MASK);
	writel((u32)val << (8 * s), d->base + (reg & ~3));
}

/*
 * One 8-byte command; the reply goes to rsp if given (LG's fgHostCmd()). LG waits for
 * STATUS_RSP_READY, which this firmware never raises under Linux (some enable that LG's boot
 * sets is missing), so a reply is also taken once the reply registers change; one that
 * doesn't change within 3 ms is the same as the last one.
 */
static int dtd_cmd(struct dtd *d, const u8 *cmd, u8 *rsp)
{
	u32 v, old0, old1, r0, r1;
	int i, ret;

	ret = readl_poll_timeout(d->base + DTD_STATUS, v, !(v & STATUS_CMD_BUSY), 100, 50000);
	if (ret)
		goto busy;
	if (v & STATUS_RSP_READY)		/* a reply nobody read */
		writel(STATUS_RSP_READY, d->base + DTD_STATUS);
	old0 = readl(d->base + DTD_RSP);
	old1 = readl(d->base + DTD_RSP + 4);
	writel(get_unaligned_le32(cmd), d->base + DTD_CMD);
	writel(get_unaligned_le32(cmd + 4), d->base + DTD_CMD + 4);
	ret = readl_poll_timeout(d->base + DTD_STATUS, v, !(v & STATUS_CMD_BUSY), 50, 50000);
	if (ret)
		goto busy;
	if (!rsp)
		return 0;
	for (i = 0; i < 30; i++) {
		v = readl(d->base + DTD_STATUS);
		r0 = readl(d->base + DTD_RSP);
		r1 = readl(d->base + DTD_RSP + 4);
		if ((v & STATUS_RSP_READY) || r0 != old0 || r1 != old1)
			break;
		usleep_range(100, 150);
	}
	if (v & STATUS_RSP_READY) {
		writel(STATUS_RSP_READY, d->base + DTD_STATUS);
		r0 = readl(d->base + DTD_RSP);
		r1 = readl(d->base + DTD_RSP + 4);
	}
	put_unaligned_le32(r0, rsp);
	put_unaligned_le32(r1, rsp + 4);
	if (rsp[7] != cmd[7]) {
		dev_dbg(d->dev, "command %02x: reply %8ph\n", cmd[7], rsp);
		return -EIO;
	}
	return 0;
busy:
	dev_err_ratelimited(d->dev, "command %02x: firmware busy (status %08x)\n", cmd[7], v);
	return -ETIMEDOUT;
}

static int dtd_cmds(struct dtd *d, const u8 (*cmds)[8], int n)
{
	int i, ret;

	for (i = 0; i < n; i++) {
		ret = dtd_cmd(d, cmds[i], NULL);
		if (ret)
			return ret;
	}
	return 0;
}

static int dtd_load(struct dtd *d, const u8 *fw, size_t len)
{
	size_t i, j;
	u32 v;
	int ret;

	for (i = 0; i < len; i += 8) {	/* LG loads 8 bytes per call */
		writel(MASK_LOAD, d->base + DTD_MASK);
		for (j = i; j < i + 8 && j < len; j += 4) {
			writel(get_unaligned_le32(fw + j), d->base + DTD_LOAD_DATA);
			ret = readl_poll_timeout(d->base + DTD_STATUS, v, !(v & STATUS_LOAD_BUSY),
						 10, 60000);
			if (ret) {
				writel(0, d->base + DTD_MASK);
				dev_err(d->dev, "code port stuck at %zx\n", j);
				return ret;
			}
		}
		writel(0, d->base + DTD_MASK);
	}
	return 0;
}

/* LG's DTD_Init(): s4LoadCode(), then vConfigHostIf(). */
static int dtd_boot(struct dtd *d, const struct firmware *fw)
{
	u8 v;
	int i, ret;

	if ((dtd_rb(d, DTD_CHIP) >> 5) != 1)
		dev_warn(d->dev, "unexpected chip id %02x\n", dtd_rb(d, DTD_CHIP));
	v = dtd_rb(d, DTD_CTRL);
	if (!(v & BIT(3))) {
		dev_err(d->dev, "RISC not ready for code (ctrl %02x)\n", v);
		return -EIO;
	}
	dtd_wb(d, 0x0dd, dtd_rb(d, 0x0dd) & ~BIT(4));
	dtd_wb(d, DTD_CTRL, 0x42);		/* hold the RISC, code port on */
	dtd_wb(d, 0x0de, 0x00);
	dtd_wb(d, 0x0de, 0x01);
	dtd_wb(d, 0x00e, 0x00);
	for (i = 0x29; i < 0x39; i++)		/* LG rewrites these as they are */
		dtd_wb(d, i, dtd_rb(d, i));
	dtd_wb(d, 0x059, dtd_rb(d, 0x059) & ~BIT(1));
	dtd_wb(d, 0x024, 0x00);			/* load address */
	dtd_wb(d, 0x025, 0x00);
	ret = dtd_load(d, fw->data, fw->size);
	if (ret)
		return ret;
	dtd_wb(d, 0x059, dtd_rb(d, 0x059) | BIT(1));
	v = dtd_rb(d, DTD_CTRL);
	if (!(v & BIT(6))) {
		dev_err(d->dev, "code not accepted (ctrl %02x)\n", v);
		return -EIO;
	}
	dtd_wb(d, DTD_CTRL, 0x04);
	for (i = 0; i < 8 && !((v = dtd_rb(d, DTD_CTRL)) & BIT(2)); i++)
		msleep(10);
	if (!(v & BIT(2))) {
		dev_err(d->dev, "RISC did not take the code (ctrl %02x)\n", v);
		return -EIO;
	}
	dtd_wb(d, DTD_CTRL, 0x01);		/* run */
	dtd_wb(d, 0x004, 0x80);			/* vConfigHostIf() */
	dtd_wb(d, 0x4a4, 0x00);
	return 0;
}

/* Under lock: the analog front end on, if LG hasn't left it on. */
static void dtd_afe_on(struct dtd *d)
{
	u32 a0, a1;

	if (!d->afe)
		return;
	a0 = readl(d->afe + AFE_ADC0);
	a1 = readl(d->afe + AFE_ADC1);
	if (!(a0 & BIT(0)) && !(a1 & GENMASK(2, 1)))
		return;
	writel(a0 & ~BIT(0), d->afe + AFE_ADC0);
	writel(a1 & ~GENMASK(2, 1), d->afe + AFE_ADC1);
	usleep_range(1000, 2000);
	dev_info(d->dev, "analog front end on (LG left it off: %08x %08x)\n", a0, a1);
}

static int dtd_init(struct dvb_frontend *fe)
{
	struct dtd *d = fe->demodulator_priv;
	const struct firmware *fw;
	int ret;

	mutex_lock(&d->lock);
	dtd_afe_on(d);
	if (d->booted) {
		mutex_unlock(&d->lock);
		return 0;
	}
	ret = request_firmware(&fw, DTD_FIRMWARE, d->dev);
	if (ret) {
		dev_err(d->dev, "no firmware %s (LG's ucCodeImage_98): %d\n", DTD_FIRMWARE, ret);
		goto out;
	}
	if (fw->size != DTD_FW_SIZE) {
		dev_err(d->dev, "%s: %zu bytes, not %u\n", DTD_FIRMWARE, fw->size, DTD_FW_SIZE);
		ret = -EINVAL;
	} else {
		ret = dtd_boot(d, fw);
	}
	release_firmware(fw);
	if (!ret) {
		d->booted = true;
		dev_info(d->dev, "firmware running\n");
	}
out:
	mutex_unlock(&d->lock);
	return ret;
}

/* LG's DTD_SetIF(): the IF NCO, -IF * 65536 / 6750 kHz (the tuner's IF is inverted). */
static int dtd_set_if(struct dtd *d, u32 if_khz)
{
	static const u8 c1[8] = { 0xe1, 0x00, 0x00, 0x03, 0x00, 0xe1, 0x01, CMD_SET_VARS };
	s32 nco = -(s32)((((if_khz << 8) / 125) << 8) / 54);
	u8 c2[8] = { nco & 0xff, (nco >> 8) & 0xff, (nco >> 16) & 7, 0xf0,
		     0x00, 0xe2, 0x04, CMD_SET_VARS };
	int ret;

	ret = dtd_cmd(d, c1, NULL);
	return ret ? ret : dtd_cmd(d, c2, NULL);
}

/* An Si2158 command behind si2157's back: send, wait for CTS */
static int dtd_tuner_cmd(struct dtd *d, const u8 *cmd, int len)
{
	u8 st = 0;
	int i, ret;

	ret = i2c_master_send(d->tuner, cmd, len);
	for (i = 0; ret >= 0 && i < 40; i++) {
		usleep_range(1000, 2000);
		ret = i2c_master_recv(d->tuner, &st, 1);
		if (ret >= 0 && (st & 0x80))	/* CTS */
			return st & 0x40 ? -EIO : 0;	/* ERR */
	}
	return ret < 0 ? ret : -ETIMEDOUT;
}

static int dtd_tuner_prop(struct dtd *d, u16 prop, u16 val)
{
	u8 cmd[6] = { 0x14, 0x00, prop & 0xff, prop >> 8, val & 0xff, val >> 8 };

	return dtd_tuner_cmd(d, cmd, sizeof(cmd));
}

static int dtd_set_frontend(struct dvb_frontend *fe)
{
	/* DTD_SetTunerPara(), DTD_Connect(): as LG sent them for 8VSB */
	static const u8 connect[][8] = {
		{ 0x80, 0x00, 0x05, 0x0c, 0xcc, 0x0c, 0x00, 0x85 },
		{ 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x11 },
		{ 0x61, 0x0f, 0x00, 0x00, 0x0f, 0x61, 0x01, 0x30 },
		{ 0x61, 0x0f, 0x00, 0xf0, 0x0f, 0x61, 0x01, 0x30 },
		{ 0x45, 0x00, 0x00, 0x80, 0x42, 0xfd, 0x0c, 0x84 },
	};
	/* DTD_SetFreq(): start the acquisition */
	static const u8 acquire[][8] = {
		{ 0x8c, 0x01, 0x00, 0x00, 0x00, 0x01, 0x01, 0x19 },
	};
	struct dtd *d = fe->demodulator_priv;
	struct dtv_frontend_properties *c = &fe->dtv_property_cache;
	u32 if_hz = 0;
	int ret;

	if (c->delivery_system != SYS_ATSC || c->modulation != VSB_8)
		return -EINVAL;
	c->bandwidth_hz = 6000000;
	if (!fe->ops.tuner_ops.set_params || !fe->ops.tuner_ops.get_if_frequency)
		return -ENODEV;
	ret = fe->ops.tuner_ops.set_params(fe);
	if (ret)
		return ret;
	fe->ops.tuner_ops.get_if_frequency(fe, &if_hz);
	/*
	 * The Si2158 as LG sets it up for this demodulator, which si2157 can't: DTV_CONFIG_IF_PORT
	 * (0x0702) IF output 1 with AGC source 1 (si2157 always writes AGC source 0, and nothing
	 * locks then), and a 6 MHz IF (DTV_LIF_FREQ, 0x0706; si2157 runs ATSC at 3.25 MHz). The
	 * tuner takes them with the next tune command.
	 */
	if (if_khz)
		if_hz = if_khz * 1000;
	ret = dtd_tuner_prop(d, 0x0702, 0x0100);
	if (!ret)
		ret = dtd_tuner_prop(d, 0x0706, if_hz / 1000);
	if (!ret) {	/* TUNER_TUNE_FREQ; set_params() would write 0x0702 again */
		u8 tune[8] = { 0x41, 0x00, 0x00, 0x00 };

		put_unaligned_le32(c->frequency, tune + 4);
		ret = dtd_tuner_cmd(d, tune, sizeof(tune));
	}
	if (ret)
		return ret;
	msleep(20);
	mutex_lock(&d->lock);
	ret = dtd_set_if(d, if_hz / 1000);
	if (!ret)
		ret = dtd_cmds(d, connect, ARRAY_SIZE(connect));
	if (!ret) {
		dtd_wb(d, 0x93e, 0x02);
		ret = dtd_set_if(d, if_hz / 1000);
	}
	if (!ret)
		ret = dtd_cmds(d, acquire, ARRAY_SIZE(acquire));
	mutex_unlock(&d->lock);
	dev_dbg(d->dev, "%u Hz, IF %u Hz: %d\n", c->frequency, if_hz, ret);
	return ret;
}

/*
 * LG's vDTDGetStatus(): command 0x20; reply byte 6 bits 5:0 all set = locked. While it
 * acquires the value climbs (0x00, 0x30, 0x38, ...); bytes 0-5 carry levels and counters.
 */
static int dtd_read_status(struct dvb_frontend *fe, enum fe_status *status)
{
	static const u8 cmd[8] = { 0, 0, 0, 0, 0, 0, 0, CMD_STATUS };
	struct dtd *d = fe->demodulator_priv;
	u8 r[8];
	int ret;

	*status = 0;
	mutex_lock(&d->lock);
	ret = d->booted ? dtd_cmd(d, cmd, r) : -ENODEV;
	mutex_unlock(&d->lock);
	if (ret == -ETIMEDOUT)		/* busy acquiring (after a tune): no lock yet */
		return 0;
	if (ret)
		return ret;
	if (verbose)
		dev_info(d->dev, "status %8ph\n", r);
	/* byte 6 goes 00, 30, 38, 3f while acquiring; empty channels show 00 and 10 */
	if ((r[6] & 0x30) == 0x30)
		*status |= FE_HAS_SIGNAL | FE_HAS_CARRIER;
	if ((r[6] & 0x38) == 0x38)
		*status |= FE_HAS_VITERBI;
	if ((r[6] & 0x3f) == 0x3f)
		*status |= FE_HAS_SYNC | FE_HAS_LOCK;
	return 0;
}

/* The firmware acquires by itself: one tune per request, then status polls (no zigzag). */
static enum dvbfe_algo dtd_get_frontend_algo(struct dvb_frontend *fe)
{
	return DVBFE_ALGO_HW;
}

static int dtd_tune(struct dvb_frontend *fe, bool re_tune, unsigned int mode_flags,
		    unsigned int *delay, enum fe_status *status)
{
	int ret;

	*delay = HZ / 5;
	if (re_tune) {
		ret = dtd_set_frontend(fe);
		if (ret)
			return ret;
	}
	return dtd_read_status(fe, status);
}

static const struct dvb_frontend_ops dtd_ops = {
	.delsys = { SYS_ATSC },
	.info = {
		.name = "MediaTek MT5398 DTD",
		.frequency_min_hz = 54 * MHz,
		.frequency_max_hz = 858 * MHz,
		.frequency_stepsize_hz = 62500,
		.caps = FE_CAN_8VSB,
	},
	.init = dtd_init,
	.set_frontend = dtd_set_frontend,
	.read_status = dtd_read_status,
	.get_frontend_algo = dtd_get_frontend_algo,
	.tune = dtd_tune,
};

static void dtd_pid_off(struct dtd *d, unsigned int i)
{
	struct dtd_pid *p = &d->pids[i];

	writel(0, d->dmx + DMX_PID(i));
	writel(0, d->dmx + DMX_UP(i) + UP_TYPE);
	usleep_range(1000, 2000);		/* a packet in flight */
	dma_free_coherent(d->dev, BUF_SIZE, p->buf, p->dma);
	p->buf = NULL;
	p->users = 0;
}

static int dtd_pid_on(struct dtd *d, unsigned int i, u16 pid)
{
	struct dtd_pid *p = &d->pids[i];
	void __iomem *up = d->dmx + DMX_UP(i);
	u32 ring, hdr;

	/* from CMA: 384 KB of contiguous pages are often not there after a while otherwise */
	p->buf = dma_alloc_coherent(d->dev, BUF_SIZE, &p->dma, GFP_KERNEL);
	if (!p->buf)
		return -ENOMEM;
	ring = p->dma;
	hdr = ring + RING_SIZE;
	p->pid = pid;
	p->users = 1;
	p->rp = ring;

	writel(0, d->dmx + DMX_PID(i));
	writel(TYPE_RAW, up + UP_TYPE);
	writel(0, up + 0x04);
	writel(0, up + 0x08);
	writel(0, up + 0x0c);
	writel(~0, up + UP_MASK);
	writel(ring, up + UP_START);
	writel(ring + RING_SIZE - 1, up + UP_END);
	writel(ring, up + UP_PKT);
	writel(ring, up + UP_WP);
	writel(ring, up + UP_RP);
	writel(hdr, up + UP_HSTART);
	writel(hdr + 0x1f7f, up + UP_HEND);
	writel(hdr, up + 0x30);
	writel(hdr, up + 0x34);
	writel(hdr, up + 0x38);
	writel(PID_ENABLE | (u32)pid << 16 | PID_RAW, d->dmx + DMX_PID(i));
	return 0;
}

/* Hands the packets between rp and wp (one contiguous piece) to the software demux. */
static void dtd_push(struct dtd *d, struct dtd_pid *p, u32 from, u32 to)
{
	u32 off = from - p->dma, len = to - from;

	if (!len)
		return;
	if (len % TS_PKT && !d->warned) {
		d->warned = true;
		dev_warn(d->dev, "PID 0x%x: %u bytes, not whole packets\n", p->pid, len);
	}
	dvb_dmx_swfilter_packets(&d->demux, p->buf + off, len / TS_PKT);
}

static void dtd_poll(struct work_struct *work)
{
	struct dtd *d = container_of(work, struct dtd, poll.work);
	unsigned int i;
	u32 v, wp, end;

	mutex_lock(&d->pid_lock);
	for (i = 0; i < ARRAY_SIZE(dmx_acks); i++) {
		v = readl(d->dmx + dmx_acks[i]);
		if (v)
			writel(v, d->dmx + dmx_acks[i]);
	}
	for (i = 0; i < NUM_PIDS; i++) {
		struct dtd_pid *p = &d->pids[i];

		if (!p->users)
			continue;
		end = p->dma + RING_SIZE;
		wp = readl(d->dmx + DMX_UP(i) + UP_WP);
		if (wp == end)
			wp = p->dma;
		if (wp < p->dma || wp > end)
			continue;
		if (wp < p->rp) {
			dtd_push(d, p, p->rp, end);
			p->rp = p->dma;
		}
		dtd_push(d, p, p->rp, wp);
		p->rp = wp;
		writel(wp, d->dmx + DMX_UP(i) + UP_RP);
	}
	if (d->active)
		schedule_delayed_work(&d->poll, 1);
	mutex_unlock(&d->pid_lock);
}

static int dtd_start_feed(struct dvb_demux_feed *feed)
{
	struct dtd *d = feed->demux->priv;
	unsigned int i, free = NUM_PIDS;
	int ret = 0;

	if (feed->pid > 0x1fff) {
		dev_warn(d->dev, "PID 0x%x: only single PIDs can be filtered\n", feed->pid);
		return -EINVAL;
	}
	mutex_lock(&d->pid_lock);
	for (i = 0; i < NUM_PIDS; i++) {
		if (d->pids[i].users && d->pids[i].pid == feed->pid) {
			d->pids[i].users++;
			goto out;
		}
		if (!d->pids[i].users && free == NUM_PIDS)
			free = i;
	}
	if (free == NUM_PIDS) {
		ret = -EBUSY;
		goto out;
	}
	ret = dtd_pid_on(d, free, feed->pid);
	if (ret)
		goto out;
	if (!d->active++)
		schedule_delayed_work(&d->poll, 0);
out:
	mutex_unlock(&d->pid_lock);
	return ret;
}

static int dtd_stop_feed(struct dvb_demux_feed *feed)
{
	struct dtd *d = feed->demux->priv;
	unsigned int i;

	mutex_lock(&d->pid_lock);
	for (i = 0; i < NUM_PIDS; i++) {
		if (!d->pids[i].users || d->pids[i].pid != feed->pid)
			continue;
		if (!--d->pids[i].users) {
			d->pids[i].users = 1;
			dtd_pid_off(d, i);
			d->active--;
		}
		break;
	}
	mutex_unlock(&d->pid_lock);
	return 0;
}

static int dtd_attach_tuner(struct dtd *d)
{
	struct si2157_config cfg = {
		.fe = &d->fe,
		.if_port = 0,		/* IF output 1, as LG; see dtd_set_frontend() */
	};
	struct i2c_board_info info = {
		I2C_BOARD_INFO("si2157", 0x60),
		.platform_data = &cfg,
	};

	request_module("si2157");
	d->tuner = i2c_new_client_device(d->tuner_i2c, &info);
	if (IS_ERR(d->tuner))
		return PTR_ERR(d->tuner);
	if (!d->tuner->dev.driver || !try_module_get(d->tuner->dev.driver->owner)) {
		i2c_unregister_device(d->tuner);
		return -EPROBE_DEFER;
	}
	return 0;
}

static void dtd_detach_tuner(struct dtd *d)
{
	module_put(d->tuner->dev.driver->owner);
	i2c_unregister_device(d->tuner);
}

static int dtd_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	struct device_node *np;
	struct dtd *d;
	int ret;

	d = devm_kzalloc(dev, sizeof(*d), GFP_KERNEL);
	if (!d)
		return -ENOMEM;
	d->dev = dev;
	mutex_init(&d->lock);
	d->base = devm_platform_ioremap_resource(pdev, 0);
	if (IS_ERR(d->base))
		return PTR_ERR(d->base);
	d->afe = devm_platform_ioremap_resource(pdev, 1);
	if (IS_ERR(d->afe)) {
		dev_warn(dev, "no analog block (reg 1): Live TV only after LG has shown it\n");
		d->afe = NULL;
	}

	np = of_parse_phandle(dev->of_node, "mediatek,demux", 0);
	if (!np)
		return dev_err_probe(dev, -EINVAL, "no mediatek,demux\n");
	d->dmx = of_iomap(np, 0);	/* mt5398-dmx holds the region */
	of_node_put(np);
	if (!d->dmx)
		return -ENOMEM;
	mutex_init(&d->pid_lock);
	INIT_DELAYED_WORK(&d->poll, dtd_poll);

	np = of_parse_phandle(dev->of_node, "mediatek,tuner-i2c", 0);
	if (!np) {
		ret = dev_err_probe(dev, -EINVAL, "no mediatek,tuner-i2c\n");
		goto err_dmxmap;
	}
	d->tuner_i2c = of_find_i2c_adapter_by_node(np);
	of_node_put(np);
	if (!d->tuner_i2c) {
		ret = -EPROBE_DEFER;
		goto err_dmxmap;
	}

	ret = dvb_register_adapter(&d->adap, "MT5398", THIS_MODULE, dev, adapter_nr);
	if (ret < 0)
		goto err_i2c;

	memcpy(&d->fe.ops, &dtd_ops, sizeof(dtd_ops));
	d->fe.demodulator_priv = d;
	ret = dtd_attach_tuner(d);
	if (ret)
		goto err_adap;
	ret = dvb_register_frontend(&d->adap, &d->fe);
	if (ret)
		goto err_tuner;

	d->demux.dmx.capabilities = DMX_TS_FILTERING | DMX_SECTION_FILTERING;
	d->demux.priv = d;
	d->demux.filternum = 32;
	d->demux.feednum = 32;
	d->demux.start_feed = dtd_start_feed;
	d->demux.stop_feed = dtd_stop_feed;
	ret = dvb_dmx_init(&d->demux);
	if (ret)
		goto err_fe;
	d->dmxdev.filternum = 32;
	d->dmxdev.demux = &d->demux.dmx;
	ret = dvb_dmxdev_init(&d->dmxdev, &d->adap);
	if (ret)
		goto err_dmx;

	platform_set_drvdata(pdev, d);
	dev_info(dev, "ATSC demodulator, tuner on %s (chip %02x, ctrl %02x)\n",
		 d->tuner_i2c->name, dtd_rb(d, DTD_CHIP), dtd_rb(d, DTD_CTRL));
	return 0;

err_dmx:
	dvb_dmx_release(&d->demux);
err_fe:
	dvb_unregister_frontend(&d->fe);
err_tuner:
	dtd_detach_tuner(d);
err_adap:
	dvb_unregister_adapter(&d->adap);
err_i2c:
	i2c_put_adapter(d->tuner_i2c);
err_dmxmap:
	iounmap(d->dmx);
	return ret;
}

static void dtd_remove(struct platform_device *pdev)
{
	struct dtd *d = platform_get_drvdata(pdev);

	dvb_dmxdev_release(&d->dmxdev);
	dvb_dmx_release(&d->demux);
	dvb_unregister_frontend(&d->fe);
	dtd_detach_tuner(d);
	dvb_frontend_detach(&d->fe);
	dvb_unregister_adapter(&d->adap);
	i2c_put_adapter(d->tuner_i2c);
	cancel_delayed_work_sync(&d->poll);
	iounmap(d->dmx);
}

static const struct of_device_id dtd_of_match[] = {
	{ .compatible = "mediatek,mt5398-dtd" },
	{ }
};
MODULE_DEVICE_TABLE(of, dtd_of_match);

static struct platform_driver dtd_driver = {
	.probe = dtd_probe,
	.remove = dtd_remove,
	.driver = {
		.name = "mt5398-dtd",
		.of_match_table = dtd_of_match,
	},
};
module_platform_driver(dtd_driver);

MODULE_DESCRIPTION("MediaTek MT5398 internal ATSC demodulator");
MODULE_LICENSE("GPL");
MODULE_FIRMWARE(DTD_FIRMWARE);
