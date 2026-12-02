/* SPDX-License-Identifier: GPL-2.0-only */
/*
 * MT5398 video decoder (drivers/media/platform/mediatek/mt5398/mt5398-vdec.c) calls for the
 * video plane driver: the decoder's own tiled picture behind an NV12 CAPTURE buffer, so the
 * video plane can scan it out instead of tiling the NV12 copy again.
 */
#ifndef __SOC_MEDIATEK_MT5398_VDEC_H
#define __SOC_MEDIATEK_MT5398_VDEC_H

#include <linux/types.h>

struct dma_buf;
struct mt5398_vdec_frame;

/*
 * What a frame holds: 64x32 luma tiles from @luma, CbCr tiles after @stride * ALIGN(@height, 32).
 * A letterboxed frame (@top > 0) is a whole 1920x1088 frame instead (CbCr after @stride * 1088),
 * black but for the @width x @height picture @top lines down.
 */
struct mt5398_vdec_frame_info {
	dma_addr_t luma;
	u32 width, height;		/* coded size (1920x1088 for 1080p) */
	u32 stride;			/* bytes per tile row / 32 lines */
	u32 top;			/* letterboxed: black lines above the picture, else 0 */
};

#if IS_ENABLED(CONFIG_VIDEO_MT5398_VDEC)
/*
 * The tiled frame behind @dbuf, an export of an NV12 CAPTURE buffer of mt5398-vdec, with a
 * reference (it stays allocated until put, even if the decoder frees its buffers), or NULL.
 */
struct mt5398_vdec_frame *mt5398_vdec_frame_get(struct dma_buf *dbuf,
						struct mt5398_vdec_frame_info *info);
/*
 * The caller shows the tiled picture itself: from now on the decoder may skip the NV12 copy
 * (untile) for pictures it decodes into this buffer.
 */
void mt5398_vdec_frame_scanout(struct mt5398_vdec_frame *f);
void mt5398_vdec_frame_put(struct mt5398_vdec_frame *f);	/* any context */
#else
static inline struct mt5398_vdec_frame *
mt5398_vdec_frame_get(struct dma_buf *dbuf, struct mt5398_vdec_frame_info *info) { return NULL; }
static inline void mt5398_vdec_frame_scanout(struct mt5398_vdec_frame *f) { }
static inline void mt5398_vdec_frame_put(struct mt5398_vdec_frame *f) { }
#endif

#endif
