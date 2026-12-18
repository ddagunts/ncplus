// SPDX-License-Identifier: GPL-2.0-only
/*
 * Panel backlight of LG NetCast TVs, switched by the MICOM (LG's standby/power
 * microcontroller) over I2C.
 *
 * LG's path (stock RELEASE, confirmed with a live capture; src/apps/ncscreen.c):
 * API_DDM_BackLight_OnOff() -> MICOM GPIO 0x2102 -> an I2C write of {0x36, 0, 0} (on) or
 * {0x37, 0, 0} (off) to the MICOM on MediaTek SIF bus 2, 8-bit address 0x52, then 10 ms
 * and a 1-byte read of the MICOM's answer, up to 3 tries. The answer is not reliable from
 * outside LG's own process (it reads 0xff while the command works), so it is only logged.
 *
 * Brightness (optional, DT "mediatek,dimming" = the MT5398 scan PWM node): the panel's
 * dimming input is driven by scan PWM channels 1 and 2 (LG's "VBR" ports), which LG's
 * system leaves running: start/high/low words in pixel clocks, channel 2 half a period
 * after channel 1. LG's _PmxSetCmdBacklt -> vDrvSetScanPWM writes high and low, and
 * vDrvSetScanPWMSW loads them with the latch bit (+0x04 bit 10). Without that pulse the
 * new words read back but the backlight doesn't follow (checked under stock and mainline,
 * user watching, 2026-12-18). LG's Backlight 0..100 measured 4.8 %..35 % (Standard, HDMI).
 * Here brightness 1..100 is the duty in percent, keeping the period and phase found at
 * probe; 0 switches the backlight off through the MICOM.
 *
 * The DRM driver blanks through this device (DPMS), and userspace can use bl_power or
 * brightness directly. Nothing is sent at probe: the stock system left the backlight on,
 * and its last duty becomes the starting brightness.
 */

#include <linux/backlight.h>
#include <linux/delay.h>
#include <linux/i2c.h>
#include <linux/io.h>
#include <linux/kernel.h>
#include <linux/math64.h>
#include <linux/mfd/lg-micom.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/of.h>
#include <linux/of_address.h>
#include <linux/platform_device.h>

#define MICOM_BL_ON	0x36
#define MICOM_BL_OFF	0x37

/* Scan PWM, offsets from 0xf0034200 (LG dtv_driver_adpt.ko vDrvSetScanPWM). */
#define SPWM_LATCH		0x04
#define SPWM_LATCH_LOAD		BIT(10)
#define SPWM_CH1_HIGH		0x0c
#define SPWM_CH1_LOW		0x10
#define SPWM_CH2_HIGH		0x18
#define SPWM_CH2_LOW		0x1c
#define SPWM_ONOFF		0x60
#define SPWM_ONOFF_CH1		BIT(27)
#define SPWM_ONOFF_CH2		BIT(28)
#define SPWM_FIELD		GENMASK(24, 0)

#define BL_MAX			100	/* brightness = duty in percent */

struct micom_bl {
	struct device *dev;
	struct lg_micom *micom;
	struct mutex lock;
	bool on;
	void __iomem *spwm;	/* NULL: on/off only */
	u32 period;		/* pixel clocks, high + low as found at probe */
	int level;		/* duty now in the scan PWM, 1..BL_MAX */
};

static void spwm_field(struct micom_bl *m, u32 off, u32 val)
{
	writel((readl(m->spwm + off) & ~SPWM_FIELD) | val, m->spwm + off);
}

/* Write channel 1 and 2's high/low for this duty, then load them with the latch pulse. */
static void spwm_set(struct micom_bl *m, int level)
{
	u32 high = clamp_t(u32, div_u64((u64)m->period * level, BL_MAX), 1, m->period - 1);
	u32 low = m->period - high;
	u32 latch;

	spwm_field(m, SPWM_CH1_HIGH, high);
	spwm_field(m, SPWM_CH1_LOW, low);
	spwm_field(m, SPWM_CH2_HIGH, high);
	spwm_field(m, SPWM_CH2_LOW, low);
	latch = readl(m->spwm + SPWM_LATCH);
	writel(latch | SPWM_LATCH_LOAD, m->spwm + SPWM_LATCH);
	msleep(40);	/* two frames at 48 Hz */
	writel(latch & ~SPWM_LATCH_LOAD, m->spwm + SPWM_LATCH);
	m->level = level;
	dev_dbg(m->dev, "duty %d%%: high %u low %u\n", level, high, low);
}

static void spwm_unmap(void *addr)
{
	iounmap(addr);
}

/*
 * Map the scan PWM if the DT names it and LG's system left channels 1 and 2 running with
 * a sane period. Returns the starting brightness: LG's last duty, or 1 (on/off only).
 */
static int spwm_probe(struct micom_bl *m)
{
	struct device_node *np;
	u32 high, low, onoff;

	np = of_parse_phandle(m->dev->of_node, "mediatek,dimming", 0);
	if (!np)
		return 1;
	m->spwm = of_iomap(np, 0);
	of_node_put(np);
	if (!m->spwm) {
		dev_warn(m->dev, "scan PWM not mapped: on/off only\n");
		return 1;
	}
	/* released after the backlight device (devres runs in reverse) */
	if (devm_add_action_or_reset(m->dev, spwm_unmap, m->spwm)) {
		m->spwm = NULL;
		return 1;
	}
	onoff = readl(m->spwm + SPWM_ONOFF);
	high = readl(m->spwm + SPWM_CH1_HIGH) & SPWM_FIELD;
	low = readl(m->spwm + SPWM_CH1_LOW) & SPWM_FIELD;
	if ((onoff & (SPWM_ONOFF_CH1 | SPWM_ONOFF_CH2)) != (SPWM_ONOFF_CH1 | SPWM_ONOFF_CH2) ||
	    high + low < 1000 || high + low > SPWM_FIELD) {
		dev_warn(m->dev, "scan PWM not as LG leaves it (on/off %08x, high %u, low %u): on/off only\n",
			 onoff, high, low);
		m->spwm = NULL;	/* unmapped by devres */
		return 1;
	}
	m->period = high + low;
	m->level = clamp_t(int, DIV_ROUND_CLOSEST_ULL((u64)high * BL_MAX, m->period), 1, BL_MAX);
	dev_info(m->dev, "brightness on the scan PWM: period %u, LG left %d%%\n",
		 m->period, m->level);
	return m->level;
}

static int micom_bl_set(struct micom_bl *m, bool on)
{
	u8 cmd[3] = { on ? MICOM_BL_ON : MICOM_BL_OFF, 0, 0 };
	struct i2c_client *client = m->micom->client;
	int tries, ret = -EIO;
	u8 ack = 0xff;

	/* the IR poll must not come between the command and its answer */
	mutex_lock(&m->micom->lock);
	for (tries = 0; tries < 3; tries++) {
		ret = i2c_master_send(client, cmd, sizeof(cmd));
		if (ret == sizeof(cmd)) {
			msleep(10);
			if (i2c_master_recv(client, &ack, 1) != 1)
				ack = 0xff;
			mutex_unlock(&m->micom->lock);
			dev_dbg(m->dev, "backlight %s, answer %02x\n", on ? "on" : "off", ack);
			return 0;
		}
		msleep(10);
	}
	mutex_unlock(&m->micom->lock);
	dev_err(m->dev, "backlight %s failed: %d\n", on ? "on" : "off", ret);
	return ret < 0 ? ret : -EIO;
}

static int micom_bl_update_status(struct backlight_device *bd)
{
	struct micom_bl *m = bl_get_data(bd);
	int level = backlight_get_brightness(bd);
	bool on = level > 0;
	int ret = 0;

	mutex_lock(&m->lock);
	/* the duty first, so switching on doesn't flash the old level */
	if (on && m->spwm && level != m->level)
		spwm_set(m, level);
	if (on != m->on) {
		ret = micom_bl_set(m, on);
		if (!ret)
			m->on = on;
	}
	mutex_unlock(&m->lock);
	return ret;
}

static const struct backlight_ops micom_bl_ops = {
	.options = BL_CORE_SUSPENDRESUME,
	.update_status = micom_bl_update_status,
};

static int micom_bl_probe(struct platform_device *pdev)
{
	struct backlight_properties props = {
		.type = BACKLIGHT_RAW,
		.power = BACKLIGHT_POWER_ON,
	};
	struct backlight_device *bd;
	struct micom_bl *m;

	m = devm_kzalloc(&pdev->dev, sizeof(*m), GFP_KERNEL);
	if (!m)
		return -ENOMEM;
	m->dev = &pdev->dev;
	m->micom = dev_get_drvdata(pdev->dev.parent);
	m->on = true;
	mutex_init(&m->lock);

	props.brightness = spwm_probe(m);
	props.max_brightness = m->spwm ? BL_MAX : 1;
	props.scale = m->spwm ? BACKLIGHT_SCALE_LINEAR : BACKLIGHT_SCALE_NON_LINEAR;

	bd = devm_backlight_device_register(&pdev->dev, "micom", &pdev->dev, m,
					    &micom_bl_ops, &props);
	if (IS_ERR(bd))
		return PTR_ERR(bd);
	platform_set_drvdata(pdev, bd);
	return 0;
}

/* Leave the panel lit for whatever runs next (the stock system after a watchdog reset). */
static void micom_bl_shutdown(struct platform_device *pdev)
{
	struct backlight_device *bd = platform_get_drvdata(pdev);
	struct micom_bl *m = bl_get_data(bd);

	if (system_state == SYSTEM_POWER_OFF)
		return;
	mutex_lock(&m->lock);
	if (!m->on && !micom_bl_set(m, true))
		m->on = true;
	mutex_unlock(&m->lock);
}

static const struct of_device_id micom_bl_of_match[] = {
	{ .compatible = "lg,netcast-micom-backlight" },
	{ }
};
MODULE_DEVICE_TABLE(of, micom_bl_of_match);

static struct platform_driver micom_bl_driver = {
	.driver = {
		.name = "lg-micom-bl",
		.of_match_table = micom_bl_of_match,
	},
	.probe = micom_bl_probe,
	.shutdown = micom_bl_shutdown,
};
module_platform_driver(micom_bl_driver);

MODULE_DESCRIPTION("LG NetCast MICOM panel backlight");
MODULE_LICENSE("GPL");
