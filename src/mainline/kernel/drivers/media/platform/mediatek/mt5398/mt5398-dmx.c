// SPDX-License-Identifier: GPL-2.0-only
/*
 * MediaTek MT5398 transport stream demux (LG NetCast TVs). For now it only stops what LG's
 * system left running.
 *
 * LG's boot hands over to Linux with the demux still active: 8 of its PID filters enabled,
 * and the demux's per-PID processor keeps writing into buffers LG allocated. Two of them (PES
 * header rings around 0x0df50000) fall inside the decoder's CMA pool, and both pools are
 * reusable, so once CMA hands its pages to the page allocator (core_initcall) the stray DMA
 * can land in any movable page, and later in decoder buffers.
 *
 * The PID index table is 80 words at +0xc00 (bit 31 enabled, PID in bits 28:16); clearing
 * bit 31 of each is what LG's _DMX_SetBypassMode does to stop them. That is done here at
 * early_initcall, before CMA releases its pages, straight from the device tree node; the
 * platform driver repeats it at probe and holds the registers for the TS path to come.
 * The per-PID processor structs at 0xf0019000 are left alone, and the demux interrupt
 * (status +0x100, enable +0x104, all set by LG) needs no handler for this.
 */

#include <linux/bitfield.h>
#include <linux/bits.h>
#include <linux/init.h>
#include <linux/io.h>
#include <linux/of.h>
#include <linux/of_address.h>
#include <linux/platform_device.h>

#define DMX_PID(i)	(0xc00 + 4 * (i))	/* PID index table */
#define  PID_ENABLE	BIT(31)
#define  PID_PID	GENMASK(28, 16)
#define DMX_NUM_PIDS	80

/* Disables every PID filter; returns how many were on. */
static unsigned int dmx_stop_filters(void __iomem *base, const char *who)
{
	unsigned int i, n = 0;
	u32 v;

	for (i = 0; i < DMX_NUM_PIDS; i++) {
		v = readl(base + DMX_PID(i));
		if (!(v & PID_ENABLE))
			continue;
		writel(v & ~PID_ENABLE, base + DMX_PID(i));
		pr_info("%s: disabled PID filter %u (PID 0x%04x)\n", who, i,
			(u32)FIELD_GET(PID_PID, v));
		n++;
	}
	return n;
}

static int __init dmx_quiesce(void)
{
	struct device_node *np;
	void __iomem *base;
	unsigned int n;

	np = of_find_compatible_node(NULL, NULL, "mediatek,mt5398-dmx");
	if (!np)
		return 0;
	base = of_iomap(np, 0);
	of_node_put(np);
	if (!base)
		return -ENOMEM;
	n = dmx_stop_filters(base, "mt5398-dmx");
	pr_info("mt5398-dmx: %u PID filter(s) left on by the boot, disabled\n", n);
	iounmap(base);
	return 0;
}
early_initcall(dmx_quiesce);

static int dmx_probe(struct platform_device *pdev)
{
	void __iomem *base;

	base = devm_platform_ioremap_resource(pdev, 0);
	if (IS_ERR(base))
		return PTR_ERR(base);
	if (dmx_stop_filters(base, dev_name(&pdev->dev)))
		dev_warn(&pdev->dev, "PID filters were on again after early_initcall\n");
	platform_set_drvdata(pdev, base);
	return 0;
}

static const struct of_device_id dmx_of_match[] = {
	{ .compatible = "mediatek,mt5398-dmx" },
	{ }
};

static struct platform_driver dmx_driver = {
	.probe = dmx_probe,
	.driver = {
		.name = "mt5398-dmx",
		.of_match_table = dmx_of_match,
		.suppress_bind_attrs = true,
	},
};
builtin_platform_driver(dmx_driver);
