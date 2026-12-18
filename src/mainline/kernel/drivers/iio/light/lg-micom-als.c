// SPDX-License-Identifier: GPL-2.0-only
/*
 * Ambient light sensor of LG NetCast TVs ("Intelligent Sensor", LG's "Eye Q"), read through
 * the MICOM (LG's standby/power microcontroller) over I2C.
 *
 * LG's path (stock RELEASE, disassembled: DDI_MICOM_EnableRGBSensor, MICOM_GetRGBSensor):
 * - enable: {0x56, ADC gain, init value, gain != 256}, 200 ms, then {0x78, 1}. The gain and
 *   init value come from LG's picture-quality table; for the sensor type this MICOM reports
 *   (register 0xf9 = 0, which LG maps to its type 2) both are 110.
 * - read: register 0xf8, 6 bytes, three big-endian 16-bit words LG calls R, G and B.
 * Without the enable the words read 0. On the TV (2026-12-18) the first word stays 0 and
 * the other two follow the light at about 2:1: room light 750/400, a hand over the sensor
 * 170/96, a phone torch 2700/1480. The values are not calibrated to lux.
 *
 * The read is a write of the register and a read in one transfer, under the MICOM lock
 * (lg-micom-ir polls the same device).
 */

#include <linux/delay.h>
#include <linux/i2c.h>
#include <linux/iio/iio.h>
#include <linux/kernel.h>
#include <linux/mfd/lg-micom.h>
#include <linux/module.h>
#include <linux/mod_devicetable.h>
#include <linux/platform_device.h>
#include <linux/unaligned.h>

#define MICOM_ALS_SETUP		0x56
#define MICOM_ALS_ENABLE	0x78
#define MICOM_REG_ALS_DATA	0xf8
#define MICOM_REG_ALS_TYPE	0xf9

#define ALS_GAIN		110
#define ALS_INIT		110

struct micom_als {
	struct device *dev;
	struct lg_micom *micom;
};

static int micom_als_read_reg(struct micom_als *als, u8 reg, u8 *buf, u16 len)
{
	struct i2c_client *c = als->micom->client;
	struct i2c_msg msgs[] = {
		{ .addr = c->addr, .flags = 0, .len = 1, .buf = &reg },
		{ .addr = c->addr, .flags = I2C_M_RD, .len = len, .buf = buf },
	};
	int ret;

	mutex_lock(&als->micom->lock);
	ret = i2c_transfer(c->adapter, msgs, ARRAY_SIZE(msgs));
	mutex_unlock(&als->micom->lock);
	return ret == ARRAY_SIZE(msgs) ? 0 : ret < 0 ? ret : -EIO;
}

static int micom_als_send(struct micom_als *als, const u8 *cmd, int len)
{
	int ret;

	mutex_lock(&als->micom->lock);
	ret = i2c_master_send(als->micom->client, cmd, len);
	mutex_unlock(&als->micom->lock);
	return ret == len ? 0 : ret < 0 ? ret : -EIO;
}

static int micom_als_enable(struct micom_als *als)
{
	const u8 setup[] = { MICOM_ALS_SETUP, ALS_GAIN, ALS_INIT, 1 };
	const u8 on[] = { MICOM_ALS_ENABLE, 1 };
	int ret;

	ret = micom_als_send(als, setup, sizeof(setup));
	if (ret)
		return ret;
	msleep(200);
	return micom_als_send(als, on, sizeof(on));
}

static int micom_als_read_raw(struct iio_dev *indio_dev, struct iio_chan_spec const *chan,
			      int *val, int *val2, long mask)
{
	struct micom_als *als = iio_priv(indio_dev);
	u8 buf[6];
	int ret;

	if (mask != IIO_CHAN_INFO_RAW)
		return -EINVAL;
	ret = micom_als_read_reg(als, MICOM_REG_ALS_DATA, buf, sizeof(buf));
	if (ret)
		return ret;
	*val = get_unaligned_be16(&buf[2 * chan->address]);
	return IIO_VAL_INT;
}

#define MICOM_ALS_CHANNEL(_mod, _addr) {				\
	.type = IIO_INTENSITY,						\
	.modified = 1,							\
	.channel2 = _mod,						\
	.address = _addr,						\
	.info_mask_separate = BIT(IIO_CHAN_INFO_RAW),			\
}

static const struct iio_chan_spec micom_als_channels[] = {
	MICOM_ALS_CHANNEL(IIO_MOD_LIGHT_RED, 0),
	MICOM_ALS_CHANNEL(IIO_MOD_LIGHT_GREEN, 1),
	MICOM_ALS_CHANNEL(IIO_MOD_LIGHT_BLUE, 2),
};

static const struct iio_info micom_als_info = {
	.read_raw = micom_als_read_raw,
};

static int micom_als_probe(struct platform_device *pdev)
{
	struct iio_dev *indio_dev;
	struct micom_als *als;
	u8 type = 0xff;
	int ret;

	indio_dev = devm_iio_device_alloc(&pdev->dev, sizeof(*als));
	if (!indio_dev)
		return -ENOMEM;
	als = iio_priv(indio_dev);
	als->dev = &pdev->dev;
	als->micom = dev_get_drvdata(pdev->dev.parent);
	if (!als->micom)
		return -EPROBE_DEFER;

	/* 0xff: the MICOM doesn't know the register (no sensor support in its firmware) */
	ret = micom_als_read_reg(als, MICOM_REG_ALS_TYPE, &type, 1);
	if (ret)
		return dev_err_probe(&pdev->dev, ret, "sensor type\n");
	if (type == 0xff)
		return dev_err_probe(&pdev->dev, -ENODEV, "no light sensor in this MICOM\n");
	ret = micom_als_enable(als);
	if (ret)
		return dev_err_probe(&pdev->dev, ret, "enable\n");
	dev_info(&pdev->dev, "light sensor type %u enabled\n", type);

	indio_dev->name = "lg-micom-als";
	indio_dev->info = &micom_als_info;
	indio_dev->modes = INDIO_DIRECT_MODE;
	indio_dev->channels = micom_als_channels;
	indio_dev->num_channels = ARRAY_SIZE(micom_als_channels);
	return devm_iio_device_register(&pdev->dev, indio_dev);
}

static const struct of_device_id micom_als_of_match[] = {
	{ .compatible = "lg,netcast-micom-light-sensor" },
	{ }
};
MODULE_DEVICE_TABLE(of, micom_als_of_match);

static struct platform_driver micom_als_driver = {
	.driver = {
		.name = "lg-micom-als",
		.of_match_table = micom_als_of_match,
	},
	.probe = micom_als_probe,
};
module_platform_driver(micom_als_driver);

MODULE_DESCRIPTION("LG NetCast MICOM ambient light sensor");
MODULE_LICENSE("GPL");
