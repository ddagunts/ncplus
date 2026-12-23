// SPDX-License-Identifier: GPL-2.0
/*
 * MediaTek MT5398 video plane (LG NetCast TVs): a V4L2 video output device that shows frames on
 * the panel's video plane, under the OSD, with no CPU conversion.
 *
 * Path: B2R ("block to raster", 0xf0026000) reads a picture in the video decoder's own layout
 * from DRAM and feeds the main video path: PDS/regen (0xf0023000), deinterlacer (0xf0024000),
 * scaler (0xf0025000), MJC frame-rate converter (0xf0036000), output stage and mixer
 * (0xf0027000), then the panel timing (0xf005e000), where the OSD planes are mixed on top.
 * Layout: luma in 64x32 tiles, then interleaved CbCr in 64x16 tiles, row-major, height padded
 * to 32 lines (what mt5398-vdec writes, its V4L2_PIX_FMT_MT5398_TILED).
 *
 * Nothing here comes from LG code. LG's stock software leaves the path set up for whatever
 * input it last showed (usually the muted analog tuner). The driver sets it up at stream start
 * for one of these B2R modes, and again whenever the mode changes:
 *   720p    1280x720 at 30 Hz (LG's timing for a 30 fps 720p clip), scaled up by the path;
 *   1080p   1920x1080 at 60 Hz (LG's timing for a 60 fps 1080p clip), shown 1:1;
 *   1080p24, 1080p23.976, 1080p50: 1920x1080 for films (match_rate, from the frame rate
 *           userspace gives with VIDIOC_S_PARM): B2R at 24, 24/1.001 or 50 Hz, the panel
 *           at 48 or 50 Hz (LG's timings for 24 and 50 fps clips), so each frame stays up
 *           for the same time (at 60 Hz a 24 fps film shows its frames for 2, 3, 2, 3
 *           refreshes). 25 fps uses 1080p50, each frame twice. The panel's pixel clock
 *           stays at 148.5 MHz (2200 x 1406 at 48.01 Hz, 2200 x 1350 at 50 Hz) and isn't
 *           locked to B2R (LG's frame tracking, DDDS, is off): at 23.976 fps the panel gains
 *           a refresh on B2R about every 17 s. A second after a film stops, if nothing
 *           streams again, the path goes back to 1080p60.
 * Per mode: the B2R clock and channel registers as LG's player leaves them (their meanings from
 * the order in which LG's _VDP_Hal* functions write them), the path words from
 * mt5398-vplane-path*.h (read back from the hardware while LG's player showed that size), then
 * the path's import triggers, which latch the new sizes (as LG's video resolution manager fires
 * them after a mode change). Without the MJC words or the triggers the panel stays black.
 *
 * Formats on the OUTPUT queue (multi-planar API, one plane):
 *   NV12   any size up to 1920x1088 (even); the CPU tiles each frame into one of the driver's
 *          scanout buffers, centred on black, and the buffer is returned at once. Up to
 *          1280x720 uses the 720p mode, anything larger the 1080p mode (allow_1080p=0: 720p,
 *          scaled down while tiling, nearest neighbour). vmalloc buffers, so DMABUFs from
 *          mt5398-vdec's NV12 CAPTURE queue import with no copy. Better still, when such a
 *          DMABUF's picture is exactly the mode's size, B2R scans out the decoder's own tiled
 *          picture behind it (mt5398_vdec_frame_get()) and nothing is tiled by the CPU; the
 *          decoder then skips its NV12 copy for that buffer too (its lazy_untile).
 *   MT64   the tiled layout, 1280x720 or 1920x1080 (tiles padded to 1088 lines); the buffer
 *          itself is scanned out (dma-contig, from the DT's memory-region) and returned when
 *          the next one is on screen.
 * Flips happen on B2R's vsync interrupt (+0x30c bit 4), so a queue faster than the mode's rate
 * shows the latest frame each vsync.
 *
 * While streaming, OSD plane 3 (the desktop, opaque) is switched off through mt5398_osd, so
 * the video fills the panel; hide_osd=0 keeps it on.
 *
 * HDMI: the main path can take an HDMI input instead of B2R. Writing a port number (1 to the DT's
 * mediatek,hdmi-ports) to the device's sysfs "hdmi" shows that input full screen (desktop off),
 * 0 goes back to B2R; starting a stream goes back too. LG's system sets the receiver up at boot and
 * it keeps running after the jump; the driver writes LG's state for the port and for the path
 * (mt5398-vplane-path-hdmi.h, from LG showing a 1080p60 source): 1080p60 sources only.
 *
 * Not done: 720p at 60 Hz, 720p films at 48/50 Hz, a window inside the desktop, deinterlacing (interlaced
 * frames are shown with their two fields woven together), audio/video sync beyond "show the
 * latest frame at the next vsync".
 */
#include <linux/debugfs.h>
#include <linux/delay.h>
#include <linux/dma-mapping.h>
#include <linux/interrupt.h>
#include <linux/io.h>
#include <linux/ktime.h>
#include <linux/math64.h>
#include <linux/module.h>
#include <linux/of.h>
#include <linux/of_reserved_mem.h>
#include <linux/platform_device.h>
#include <linux/seq_file.h>
#include <linux/slab.h>
#include <linux/soc/mediatek/mt5398-osd.h>
#include <linux/soc/mediatek/mt5398-vdec.h>
#include <linux/spinlock.h>
#include <linux/videodev2.h>
#include <linux/workqueue.h>
#include <media/v4l2-ctrls.h>
#include <media/v4l2-device.h>
#include <media/v4l2-ioctl.h>
#include <media/videobuf2-dma-contig.h>
#include <media/videobuf2-v4l2.h>
#include <media/videobuf2-vmalloc.h>

#include "mt5398-vplane-path.h"
#include "mt5398-vplane-path-1080p.h"
#include "mt5398-vplane-path-rate.h"
#include "mt5398-vplane-path-hdmi.h"

#define DRV_NAME "mt5398-vplane"

#define V4L2_PIX_FMT_MT5398_TILED v4l2_fourcc('M', 'T', '6', '4')

/* the largest B2R mode (1080p): scanout buffers and row buffers are sized for it */
#define VP_MAX_W	1920
#define VP_MAX_SIZE	(VP_MAX_W * ALIGN(1080, 32) * 3 / 2)
#define NV12_MAX_W	1920	/* larger NV12 than the mode is scaled down while tiling */
#define NV12_MAX_H	1088
#define NSCAN		4	/* NV12: shown, the one before it (still latching), pending, writing */

/* B2R, HD channel at +0x000 (SD at +0x100 is left off) */
#define B2R_Y		0x000
#define B2R_C		0x004
#define B2R_SIZE	0x01c	/* width / 2 | height << 20 */
#define B2R_TIMING	0x020	/* htotal * 2 - 1 | (vtotal - 1) << 16 */
#define B2R_PITCH	0x028	/* bytes / 16 */
#define B2R_UPDATE	0x030	/* bit 0, set after enabling */
#define B2R_STATUS	0x03c	/* line counter bits 27:16 */
#define B2R_ENABLE	0x040	/* 0x11, then | 0x04 */
#define B2R_RV_Y	0x050	/* right view (3D); LG keeps it equal to the left in 2D */
#define B2R_RV_C	0x054
#define B2R_SHARED	0x300
#define B2R_IRQ		0x30c	/* W1C: bit 4 HD vsync, bit 5 SD vsync */
#define B2R_IRQ_HD	BIT(4)
#define B2R_IRQ_SD	BIT(5)

/*
 * CKGEN words LG's player sets with B2R (+0x228 bit 0 = B2R clock on, last). +0x22c is the B2R
 * pixel clock, 216 MHz * M / N with N << 16 | M: 125/364 = 74.18 MHz (720p30, i.e. 29.97 Hz),
 * 11/16 = 148.5 MHz (1080p60, 1080p50), 11/32 = 74.25 MHz (1080p24). +0x378 follows the
 * frame rate (about 250.3 per Hz: 0x1777 at 24, 0x1d55 at 30, 0x30e3 at 50, 0x3aaa at 60;
 * LG gives the nominal rate for 29.97 too). Captured 2026-11-26 (720p) and 2026-11-30 (1080p,
 * LG's player at 24, 25, 30, 50 and 60 fps). 1080p23.976 is 1080p24 on 720p30's 74.18 MHz.
 */
static const u32 ckgen_720p30[][2] = {
	{ 0x22c, 0x016c007d },
	{ 0x378, 0x80001d55 },
	{ 0x394, 0x00000002 },
};
static const u32 ckgen_1080p60[][2] = {
	{ 0x22c, 0x0010000b },
	{ 0x378, 0x80003aaa },
	{ 0x394, 0x00000002 },
};
static const u32 ckgen_1080p24[][2] = {
	{ 0x22c, 0x0020000b },
	{ 0x378, 0x80001777 },
	{ 0x394, 0x00000002 },
};
static const u32 ckgen_1080p23976[][2] = {
	{ 0x22c, 0x016c007d },
	{ 0x378, 0x80001777 },
	{ 0x394, 0x00000002 },
};
static const u32 ckgen_1080p50[][2] = {
	{ 0x22c, 0x0010000b },
	{ 0x378, 0x800030e3 },
	{ 0x394, 0x00000002 },
};
#define CKGEN_B2R_ON	0x228

/* the HD channel's mode words, as LG's player leaves them */
static const u32 b2r_720p30[][2] = {
	{ 0x008, 0x00000808 }, { 0x00c, 0 }, { 0x010, 0 }, { 0x014, 0 },
	{ 0x018, 0x00108080 },
	{ B2R_SIZE, (1280 / 2) | 720 << 20 },
	{ B2R_TIMING, 0x02ed0ce3 },	/* 3300 x 750 (htotal - 1 | (vtotal - 1) << 16) */
	{ 0x024, 0x00020005 },
	{ B2R_PITCH, 1280 / 16 },
	{ 0x02c, 0x00a08403 },
	{ 0x034, 0x0080087f }, { 0x038, 0 },
	{ 0x044, 0x001f001f }, { 0x048, 0 }, { 0x04c, 0 },
	{ 0x058, 0x0000ff00 }, { 0x05c, 0 },
};
static const u32 b2r_1080p60[][2] = {
	{ 0x008, 0x00000808 }, { 0x00c, 0 }, { 0x010, 0 }, { 0x014, 0 },
	{ 0x018, 0x00108080 },
	{ B2R_SIZE, (1920 / 2) | 1080 << 20 },
	{ B2R_TIMING, 0x04640897 },	/* 2200 x 1125 */
	{ 0x024, 0x00000007 },
	{ B2R_PITCH, 1920 / 16 },
	{ 0x02c, 0x00a08401 },
	{ 0x034, 0x0080087f }, { 0x038, 0 },
	{ 0x044, 0x001f001f }, { 0x048, 0 }, { 0x04c, 0 },
	{ 0x058, 0x0000ff00 }, { 0x05c, 0 },
};
#define B2R_SHARED_VAL	0x00010089	/* the same for all modes */
/* B2R_TIMING of the 1080p film modes; LG changes nothing else in B2R for them */
#define B2R_TIMING_1080P24	0x04640abd	/* 2750 x 1125 */
#define B2R_TIMING_1080P50	0x04640a4f	/* 2640 x 1125 */

struct vp_mode {
	const char *name;
	u32 w, h;			/* B2R picture; tiles are padded to 32 lines */
	const u32 (*ckgen)[2];
	unsigned int n_ckgen;
	const u32 (*b2r)[2];
	unsigned int n_b2r;
	const u32 (*path)[2];
	unsigned int n_path;
	const u32 (*rate)[2];		/* after the path table: the panel's rate */
	unsigned int n_rate;
	u32 b2r_timing;			/* B2R_TIMING if not the b2r table's */
	u32 mhz;			/* B2R's frame rate in mHz */
};

#define VP_TABLE(t) t, ARRAY_SIZE(t)
/* the first two are the sizes (VIDIOC_ENUM_FRAMESIZES), the rest 1080p at other rates */
static const struct vp_mode vp_modes[] = {
	{ "720p30", 1280, 720, VP_TABLE(ckgen_720p30), VP_TABLE(b2r_720p30),
	  VP_TABLE(vplane_path_720p), VP_TABLE(vplane_rate_60), 0, 29970 },
	{ "1080p60", 1920, 1080, VP_TABLE(ckgen_1080p60), VP_TABLE(b2r_1080p60),
	  VP_TABLE(vplane_path_1080p), VP_TABLE(vplane_rate_60), 0, 60000 },
	{ "1080p24", 1920, 1080, VP_TABLE(ckgen_1080p24), VP_TABLE(b2r_1080p60),
	  VP_TABLE(vplane_path_1080p), VP_TABLE(vplane_rate_1080p24), B2R_TIMING_1080P24, 24000 },
	{ "1080p23.976", 1920, 1080, VP_TABLE(ckgen_1080p23976), VP_TABLE(b2r_1080p60),
	  VP_TABLE(vplane_path_1080p), VP_TABLE(vplane_rate_1080p24), B2R_TIMING_1080P24, 23976 },
	{ "1080p50", 1920, 1080, VP_TABLE(ckgen_1080p50), VP_TABLE(b2r_1080p60),
	  VP_TABLE(vplane_path_1080p), VP_TABLE(vplane_rate_1080p50), B2R_TIMING_1080P50, 50000 },
};
/*
 * LG's live-input words, put back first. When LG shows a live input at the jump (fire.sh presses
 * HOME so that LG's audio keeps playing: it goes back to the TV input), LG leaves its main path
 * fed and sized for that input (an empty analog channel: the scaler measures 704 x 241), and
 * the mode tables above don't cover the words that select it: the panel stayed black, or showed
 * a small garbled picture in the top left corner (2026-12-02). Each of these had the same value
 * in all 21 earlier read-backs (LG idle and playing at every rate, mainline at 720p and 1080p),
 * so they are only different, and only written to anything new, after a live input.
 * A digital channel showing at the jump (LG starts on its last input, Live TV, and fire.sh jumps
 * some 25 s after power-on) also leaves the deinterlacer and the scaler set for it: the lower
 * two thirds of every channel came out garbled, with lines out of order. Those words, from the
 * same 16 mainline read-backs, put right while a channel played, fixed it (2026-12-23).
 */
static const u32 vplane_path_undo_live[][2] = {
	{ 0xf000d3e0, 0x00000000 },
	{ 0xf0022404, 0x2a130f07 }, { 0xf0022420, 0x22308a07 }, { 0xf0022478, 0x8888aaaa },
	{ 0xf00227c0, 0x200602d0 }, { 0xf00227d0, 0x00606200 }, { 0xf00227e8, 0xc000c000 },
	{ 0xf00227fc, 0xd0090981 },
	{ 0xf00231bc, 0x00000000 }, { 0xf00231c0, 0x00000000 },	/* the regen crop LG sets for a live input */
	{ 0xf00236e4, 0x33643360 },
	{ 0xf0023714, 0x1cf44b33 },
	{ 0xf0024210, 0x84442021 }, { 0xf0024220, 0x14140040 },	/* the deinterlacer, for a digital channel */
	{ 0xf0024408, 0x10003020 }, { 0xf002441c, 0x00100200 }, { 0xf0024420, 0x00140280 },
	{ 0xf0024430, 0x000600e0 }, { 0xf0024438, 0x00000040 }, { 0xf002443c, 0x00003010 },
	{ 0xf002445c, 0x20080008 }, { 0xf0024508, 0x0c090090 },
	{ 0xf0024558, 0x0c802812 }, { 0xf002455c, 0x00008000 },
	{ 0xf0024510, 0x081d1c04 }, { 0xf0024514, 0x02080802 }, { 0xf0024518, 0x270f0f02 },
	{ 0xf002451c, 0x00140c04 }, { 0xf0024524, 0x20120e08 }, { 0xf0024580, 0x01d08200 },
	{ 0xf0024648, 0x22084000 },
	{ 0xf0025244, 0x07800438 }, { 0xf00252dc, 0x00000000 }, { 0xf0025318, 0x00600000 },
	{ 0xf002531c, 0x00000000 }, { 0xf0025344, 0x000003ff },
	{ 0xf0036024, 0xc0000fff }, { 0xf0036148, 0x00000437 }, { 0xf0036414, 0x10f98802 },
	{ 0xf003647c, 0x00008003 }, { 0xf0036480, 0xc0808000 }, { 0xf0036488, 0x99663300 },
	{ 0xf003648c, 0x000000cc }, { 0xf0036658, 0x00000001 }, { 0xf0036808, 0x025abc3e },
	{ 0xf003680c, 0x20401e00 },
};

#define MODE_720P	(&vp_modes[0])
#define MODE_1080P	(&vp_modes[1])
#define MODE_1080P24	(&vp_modes[2])
#define MODE_1080P23976	(&vp_modes[3])
#define MODE_1080P50	(&vp_modes[4])
#define N_SIZES		2

static u32 mode_luma(const struct vp_mode *m)
{
	return m->w * ALIGN(m->h, 32);		/* 64x32 tiles */
}

/* the main path's import triggers (bits set, except the scaler's, which is pulsed) */
#define PDS_IMPORT	0xf0023164	/* bit 4 */
#define REGEN_IMPORT	0xf00231b0	/* bit 25 */
#define DI_SETRES	0xf0024010	/* bit 27 */
#define SCALER_IMPORT	0xf0025228	/* bit 1: 1 = import off, back to 0 */
/*
 * The panel timing's latch (bit 30, cleared by the hardware): without it a new vertical total
 * reads back but the line counter keeps wrapping at the old one (2026-12-17). LG fires it after
 * every timing change (vDrvSetLCDTiming, then vDrvFireImportPortection: vPscSetData(1)).
 */
#define PSC_SET_DATA	0xf005e304

static bool hide_osd = true;
module_param(hide_osd, bool, 0644);
MODULE_PARM_DESC(hide_osd, "switch the OSD (desktop) off while a video is streaming [default on]");

static bool direct = true;
module_param(direct, bool, 0644);
MODULE_PARM_DESC(direct, "NV12 DMABUFs from mt5398-vdec of the mode's size: scan out the decoder's "
		 "tiled picture instead of tiling the NV12 copy [default on]");

/*
 * NV12 direct holds up to three queue buffers (pending, on screen, and the one B2R read until
 * the last vsync), each for longer when a 24/25 fps frame stays up for 2-3 vsyncs. v4l2sink's
 * dmabuf-import keeps two of its own unless told, then waits for each DQBUF, and its upstream
 * drops frames as late: 4 fixed 30/50/60 fps (50% -> 98% at 1080p60), 6 also 24/25 (65% ->
 * 100% at 1080p25), 8 gained nothing (2026-11-30).
 */
static unsigned int min_buffers = 6;
module_param(min_buffers, uint, 0444);
MODULE_PARM_DESC(min_buffers, "V4L2_CID_MIN_BUFFERS_FOR_OUTPUT: queue buffers userspace should "
		 "keep [default 6]");

static bool allow_1080p = true;
module_param(allow_1080p, bool, 0644);
MODULE_PARM_DESC(allow_1080p, "use the 1080p60 mode for sources larger than 1280x720; off: "
		 "scale them down to the 720p mode [default on]");

static bool match_rate = true;
module_param(match_rate, bool, 0644);
MODULE_PARM_DESC(match_rate, "1080p films at 23.976, 24, 25 or 50 fps (VIDIOC_S_PARM): run B2R "
		 "and the panel at 48 or 50 Hz instead of 60 [default on]");

/* the mode for a source of this size and, if known (else 0), frame rate in mHz */
static const struct vp_mode *pick_mode(u32 w, u32 h, u32 mhz)
{
	if (!allow_1080p || (w <= 1280 && h <= 720))
		return MODE_720P;
	if (!match_rate)
		return MODE_1080P;
	if (mhz >= 23900 && mhz < 23988)
		return MODE_1080P23976;
	if (mhz >= 23988 && mhz <= 24100)
		return MODE_1080P24;
	if ((mhz >= 24900 && mhz <= 25100) || (mhz >= 49800 && mhz <= 50200))
		return MODE_1080P50;
	return MODE_1080P;
}

/* the frame rate in mHz of a time per frame, 0 if none */
static u32 fract_mhz(const struct v4l2_fract *t)
{
	return t->numerator && t->denominator ?
	       (u32)div_u64((u64)t->denominator * 1000, t->numerator) : 0;
}

static bool tile_unbound;
module_param(tile_unbound, bool, 0644);
MODULE_PARM_DESC(tile_unbound, "NV12: tile on an unbound high-priority workqueue (any CPU) instead of "
		 "the CPU that queued the work [default off]");

/* path register windows, in the DT's reg order after "b2r" */
enum { W_CKGEN, W_PATH, W_POST, W_TIMING, W_MJC, W_NUM, W_HDMI = W_NUM, W_HDMI_PHY, W_ALL };
static const char *const win_names[W_ALL] = { "ckgen", "path", "post", "timing", "mjc",
					      "hdmi", "hdmi-phy" };	/* the last two optional */

/* CKGEN: the main path's input clock, 1 for an HDMI input (0 for B2R; vplane_path_undo_live) */
#define CKGEN_MAIN_SRC	0x3e0

struct vplane_buf {
	struct vb2_v4l2_buffer vb;
	struct list_head list;
	u64 t_queued;			/* ktime ns at buf_queue */
	u32 chroma_h;			/* NV12: CbCr starts at this many lines (the decoder pads to 1088) */
	struct mt5398_vdec_frame *frame;	/* NV12 direct: the decoder's tiled picture, shown */
	dma_addr_t tiled;
};

struct vplane_scan {
	void *va;
	dma_addr_t dma;
};

/* what is on screen, or about to be: a scanout buffer (NV12) or a queue buffer (MT64) */
struct vplane_slot {
	int scan;			/* NV12: scanout index, or -1 */
	struct vplane_buf *buf;		/* MT64, or NULL */
};

struct vplane {
	struct device *dev;
	struct v4l2_device v4l2;
	struct v4l2_ctrl_handler hdl;
	struct video_device vdev;
	struct mutex lock;		/* vdev and queue */
	struct vb2_queue queue;
	struct v4l2_pix_format_mplane fmt;
	const struct vp_mode *mode;	/* for fmt (and tpf, from stream start) */
	struct v4l2_fract tpf;		/* VIDIOC_S_PARM's time per frame, 0/0 if not given */
	struct delayed_work back_to_60;	/* after a film at another rate */

	void __iomem *b2r;
	struct { phys_addr_t phys; resource_size_t size; void __iomem *va; } win[W_ALL];
	const struct vp_mode *hw_mode;	/* what the path is set up for, or NULL (as LG left it) */
	unsigned int hdmi_ports;	/* the DT's mediatek,hdmi-ports, 0 if HDMI can't be shown */
	unsigned int hdmi;		/* the HDMI port shown (from 1), 0 for B2R; under lock */
	bool desktop;			/* sysfs "desktop": the OSD shown over the video; under lock */

	struct vplane_scan scan[NSCAN];
	struct workqueue_struct *wq;	/* tile_unbound */
	struct workqueue_struct *tile_wq; /* the one in use, chosen at stream on */
	struct work_struct tile_work;
	/* NV12: where the picture goes (place_picture), the scaled row and its source columns */
	u32 dw, dh, ox, oy;
	u16 xmap[VP_MAX_W];
	u8 line[VP_MAX_W];

	/* Under slock. */
	spinlock_t slock;
	bool running;
	struct list_head queued;
	struct vplane_slot pending, shown, prev;
	unsigned int scan_busy;		/* NV12: bit per scanout buffer being written */
	u64 scan_t[NSCAN];		/* NV12: when the frame now in each scanout buffer was queued */
	/* debugfs "stats" */
	u64 n_irq, n_flip, n_drop, n_tiled, n_queued, n_nofree, n_direct, tile_ns, tile_max_ns;
	u64 lat_ns, lat_max_ns;		/* buf_queue to the flip that shows the frame */

	struct dentry *dbg;
};

static inline struct vplane_buf *to_vbuf(struct vb2_buffer *vb)
{
	return container_of(to_vb2_v4l2_buffer(vb), struct vplane_buf, vb);
}

/* B2R's clock: off after a cold boot (LG only turns it on to play), and B2R isn't read then */
static bool b2r_clocked(const struct vplane *vp)
{
	return readl(vp->win[W_CKGEN].va + CKGEN_B2R_ON) & 1;
}

static bool native_fmt(const struct vplane *vp)
{
	return vp->fmt.pixelformat == V4L2_PIX_FMT_MT5398_TILED;
}

/* ---- registers ---- */

static void __iomem *path_reg(struct vplane *vp, u32 phys)
{
	int i;

	for (i = 0; i < W_ALL; i++)
		if (vp->win[i].va && phys >= vp->win[i].phys && phys + 4 <= vp->win[i].phys + vp->win[i].size)
			return vp->win[i].va + (phys - vp->win[i].phys);
	return NULL;
}

static void path_set_bits(struct vplane *vp, u32 phys, u32 set, u32 clr)
{
	void __iomem *r = path_reg(vp, phys);

	writel((readl(r) & ~clr) | set, r);
}

/* the path's import triggers, which latch the sizes it measures of its input */
static void fire_imports(struct vplane *vp)
{
	path_set_bits(vp, PDS_IMPORT, BIT(4), 0);
	path_set_bits(vp, REGEN_IMPORT, BIT(25), 0);
	path_set_bits(vp, DI_SETRES, BIT(27), 0);
	path_set_bits(vp, SCALER_IMPORT, BIT(1), 0);
	path_set_bits(vp, SCALER_IMPORT, 0, BIT(1));
	path_set_bits(vp, PSC_SET_DATA, BIT(30), 0);
}

static void b2r_show(struct vplane *vp, dma_addr_t luma)
{
	u32 c = luma + mode_luma(vp->mode);

	writel(luma, vp->b2r + B2R_Y);
	writel(c, vp->b2r + B2R_C);
	writel(luma, vp->b2r + B2R_RV_Y);
	writel(c, vp->b2r + B2R_RV_C);
}

/*
 * B2R clock and mode, the path and rate tables, the import triggers for @m (of vp->mode's
 * size); B2R shows @luma. Sleeps.
 */
static void vplane_hw_setup(struct vplane *vp, const struct vp_mode *m, dma_addr_t luma)
{
	void __iomem *ck = vp->win[W_CKGEN].va;
	unsigned int i, undone = 0;

	/* before B2R starts, so that the path measures B2R and not LG's input */
	for (i = 0; i < ARRAY_SIZE(vplane_path_undo_live); i++) {
		void __iomem *r = path_reg(vp, vplane_path_undo_live[i][0]);

		if (readl(r) != vplane_path_undo_live[i][1]) {
			writel(vplane_path_undo_live[i][1], r);
			undone++;
		}
	}
	if (undone)
		dev_info(vp->dev, "%u words of LG's live input put back\n", undone);

	for (i = 0; i < m->n_ckgen; i++)
		writel(m->ckgen[i][1], ck + m->ckgen[i][0]);
	writel(readl(ck + CKGEN_B2R_ON) | 1, ck + CKGEN_B2R_ON);

	writel(0, vp->b2r + B2R_ENABLE);
	b2r_show(vp, luma);
	for (i = 0; i < m->n_b2r; i++)
		writel(m->b2r[i][1], vp->b2r + m->b2r[i][0]);
	if (m->b2r_timing)
		writel(m->b2r_timing, vp->b2r + B2R_TIMING);
	writel(B2R_SHARED_VAL, vp->b2r + B2R_SHARED);
	writel(0x11, vp->b2r + B2R_ENABLE);
	writel(0x15, vp->b2r + B2R_ENABLE);
	writel(readl(vp->b2r + B2R_UPDATE) | 1, vp->b2r + B2R_UPDATE);

	/*
	 * The triggers latch what the path measures of its input, so B2R must have been running
	 * its new mode for a few frames first: fired right after the writes, they latch the old
	 * input's sizes and the panel stays black (seen on a cold boot).
	 */
	msleep(100);
	for (i = 0; i < m->n_path; i++)
		writel(m->path[i][1], path_reg(vp, m->path[i][0]));
	for (i = 0; i < m->n_rate; i++)
		writel(m->rate[i][1], path_reg(vp, m->rate[i][0]));
	msleep(50);

	fire_imports(vp);

	vp->hw_mode = m;
	dev_info(vp->dev, "video path set up for %s (%u path words)\n", m->name, m->n_path);
}

/* ---- NV12 -> tiled ---- */

static void fill_black(const struct vplane *vp, void *dst)
{
	u32 luma = mode_luma(vp->mode);

	memset(dst, 0x10, luma);
	memset(dst + luma, 0x80, luma / 2);
}

/*
 * One row of a plane into the tiles (th lines, tb bytes per tile, picture pw wide) at line dy,
 * column ox.
 */
static void put_row(u8 *plane, u32 pw, u32 th, u32 tb, u32 dy, u32 ox, const u8 *row, u32 len)
{
	u8 *d = plane + (dy / th) * (pw * th) + (dy % th) * 64 + (ox / 64) * tb;
	u32 x;

	for (x = 0; x < len; x += 64, d += tb)
		memcpy(d, row + x, min(64u, len - x));
}

/*
 * One NV12 frame (w x h, bytes per line bpl, chroma right after the luma) into a scanout
 * buffer as a dw x dh picture at (ox, oy): ox a multiple of 64, oy and dh even. Larger
 * pictures are scaled down (nearest neighbour, columns from xmap). Only the picture's
 * area is written.
 */
static void tile_nv12(struct vplane *vp, void *dst, const u8 *src, u32 chroma_h)
{
	const struct v4l2_pix_format_mplane *f = &vp->fmt;
	u32 bpl = f->plane_fmt[0].bytesperline, w = f->width, h = f->height;
	u32 dw = vp->dw, dh = vp->dh, ox = vp->ox, oy = vp->oy, pw = vp->mode->w, x, y;
	const u8 *csrc = src + bpl * chroma_h;
	bool scale = dw != w || dh != h;
	u8 *line = vp->line;

	for (y = 0; y < dh; y++) {
		const u8 *s = src + (scale ? y * h / dh : y) * bpl;

		if (scale) {
			for (x = 0; x < dw; x++)
				line[x] = s[vp->xmap[x]];
			s = line;
		}
		put_row(dst, pw, 32, 2048, oy + y, ox, s, dw);
	}
	for (y = 0; y < dh / 2; y++) {
		const u8 *s = csrc + (scale ? y * (h / 2) / (dh / 2) : y) * bpl;

		if (scale) {
			for (x = 0; x < dw; x += 2) {
				u32 sx = vp->xmap[x] & ~1u;

				line[x] = s[sx];
				line[x + 1] = s[sx + 1];
			}
			s = line;
		}
		put_row(dst + mode_luma(vp->mode), pw, 16, 1024, oy / 2 + y, ox, s, dw);
	}
}

/* Where the picture goes: as it is if it fits, else scaled down to fit (aspect kept). */
static void place_picture(struct vplane *vp)
{
	u32 w = vp->fmt.width, h = vp->fmt.height, mw = vp->mode->w, mh = vp->mode->h, x;

	vp->dw = w;
	vp->dh = h;
	if (w > mw || h > mh) {
		if ((u64)w * mh > (u64)h * mw) {
			vp->dw = mw;
			vp->dh = min_t(u32, mh, ALIGN(DIV_ROUND_CLOSEST(h * mw, w), 2));
		} else {
			vp->dh = mh;
			vp->dw = min_t(u32, mw, ALIGN(DIV_ROUND_CLOSEST(w * mh, h), 2));
		}
	}
	for (x = 0; x < vp->dw; x++)
		vp->xmap[x] = x * w / vp->dw;
	vp->ox = ((mw - vp->dw) / 2) & ~63u;
	vp->oy = ((mh - vp->dh) / 2) & ~1u;
}

/* ---- flips ---- */

/* Give a queue buffer back, and the decoder frame it showed (NV12 direct). Any context. */
static void buf_done(struct vplane_buf *buf, enum vb2_buffer_state st)
{
	struct mt5398_vdec_frame *f = buf->frame;

	buf->frame = NULL;
	vb2_buffer_done(&buf->vb.vb2_buf, st);
	mt5398_vdec_frame_put(f);
}

/* Under slock: give a slot back (NV12: the scanout buffer is free again). */
static void slot_release(struct vplane *vp, struct vplane_slot *s, enum vb2_buffer_state st)
{
	if (s->buf)
		buf_done(s->buf, st);
	s->buf = NULL;
	s->scan = -1;
}

/* what B2R reads for a slot */
static dma_addr_t slot_dma(struct vplane *vp, const struct vplane_slot *s)
{
	if (!s->buf)
		return vp->scan[s->scan].dma;
	if (s->buf->frame)
		return s->buf->tiled;
	return vb2_dma_contig_plane_dma_addr(&s->buf->vb.vb2_buf, 0);
}

static bool slot_empty(const struct vplane_slot *s)
{
	return s->scan < 0 && !s->buf;
}

/* NV12: a scanout buffer that is not on screen, latching, pending or being written. */
static int scan_free(struct vplane *vp)
{
	int i;

	for (i = 0; i < NSCAN; i++)
		if (i != vp->shown.scan && i != vp->prev.scan && i != vp->pending.scan &&
		    !(vp->scan_busy & BIT(i)))
			return i;
	return -1;
}

static void tile_kick(struct vplane *vp)
{
	queue_work(vp->tile_wq, &vp->tile_work);
}

static void tile_work(struct work_struct *w)
{
	struct vplane *vp = container_of(w, struct vplane, tile_work);
	struct vplane_buf *buf;
	unsigned long flags;
	ktime_t t0;
	u64 tq;
	int i;

	for (;;) {
		spin_lock_irqsave(&vp->slock, flags);
		buf = list_first_entry_or_null(&vp->queued, struct vplane_buf, list);
		i = buf && vp->running ? scan_free(vp) : -1;
		if (i < 0) {
			if (buf && vp->running)
				vp->n_nofree++;		/* waits for the next flip's kick */
			spin_unlock_irqrestore(&vp->slock, flags);
			return;
		}
		list_del(&buf->list);
		vp->scan_busy |= BIT(i);
		spin_unlock_irqrestore(&vp->slock, flags);

		t0 = ktime_get();
		tile_nv12(vp, vp->scan[i].va, vb2_plane_vaddr(&buf->vb.vb2_buf, 0), buf->chroma_h);
		t0 = ktime_sub(ktime_get(), t0);
		tq = buf->t_queued;
		buf_done(buf, VB2_BUF_STATE_DONE);

		spin_lock_irqsave(&vp->slock, flags);
		vp->scan_busy &= ~BIT(i);
		vp->scan_t[i] = tq;
		vp->tile_ns += ktime_to_ns(t0);
		vp->tile_max_ns = max_t(u64, vp->tile_max_ns, ktime_to_ns(t0));
		vp->n_tiled++;
		if (!slot_empty(&vp->pending)) {
			vp->n_drop++;		/* never shown: the newer frame wins */
			slot_release(vp, &vp->pending, VB2_BUF_STATE_DONE);
		}
		vp->pending.scan = i;
		spin_unlock_irqrestore(&vp->slock, flags);
	}
}

static irqreturn_t vplane_irq(int irq, void *data)
{
	struct vplane *vp = data;
	u32 st = readl(vp->b2r + B2R_IRQ) & (B2R_IRQ_HD | B2R_IRQ_SD);
	bool more = false;

	if (!st)
		return IRQ_NONE;
	writel(st, vp->b2r + B2R_IRQ);
	if (!(st & B2R_IRQ_HD))
		return IRQ_HANDLED;

	spin_lock(&vp->slock);
	vp->n_irq++;
	if (vp->running) {
		struct vplane_slot next = { .scan = -1 };

		/* the one replaced at the last vsync has been read for a whole frame now */
		slot_release(vp, &vp->prev, VB2_BUF_STATE_DONE);
		if (native_fmt(vp)) {
			next.buf = list_first_entry_or_null(&vp->queued, struct vplane_buf, list);
			if (next.buf)
				list_del(&next.buf->list);
		} else {
			next = vp->pending;
			vp->pending.buf = NULL;
			vp->pending.scan = -1;
		}
		if (!slot_empty(&next)) {
			u64 lat = ktime_get_ns() - (next.buf ? next.buf->t_queued : vp->scan_t[next.scan]);

			vp->lat_ns += lat;
			vp->lat_max_ns = max(vp->lat_max_ns, lat);
			b2r_show(vp, slot_dma(vp, &next));
			vp->prev = vp->shown;
			vp->shown = next;
			vp->n_flip++;
			more = !native_fmt(vp);
		}
	}
	spin_unlock(&vp->slock);
	if (more)
		tile_kick(vp);		/* a scanout buffer may be free */
	return IRQ_HANDLED;
}

/* ---- vb2 ---- */

static int vp_queue_setup(struct vb2_queue *q, unsigned int *nbufs, unsigned int *nplanes,
			  unsigned int sizes[], struct device *alloc_devs[])
{
	struct vplane *vp = vb2_get_drv_priv(q);
	u32 size = vp->fmt.plane_fmt[0].sizeimage;

	if (*nplanes)
		return *nplanes != 1 || sizes[0] < size ? -EINVAL : 0;
	*nplanes = 1;
	sizes[0] = size;
	return 0;
}

static int vp_buf_prepare(struct vb2_buffer *vb)
{
	struct vplane *vp = vb2_get_drv_priv(vb->vb2_queue);
	u32 size = vp->fmt.plane_fmt[0].sizeimage;

	if (vb2_plane_size(vb, 0) < size)
		return -EINVAL;
	if (!vb2_get_plane_payload(vb, 0))
		vb2_set_plane_payload(vb, 0, size);
	if (!native_fmt(vp) && !vb2_plane_vaddr(vb, 0))
		return -EFAULT;		/* an imported DMABUF that can't be mapped */
	return 0;
}

/*
 * NV12 from mt5398-vdec (a DMABUF of its CAPTURE queue): the decoder's padded height for the
 * chroma, and, if its tiled picture is exactly the mode's size, that picture to scan out.
 */
static void find_vdec_frame(struct vplane *vp, struct vplane_buf *buf)
{
	struct vb2_buffer *vb = &buf->vb.vb2_buf;
	const struct vp_mode *m = vp->mode;
	struct mt5398_vdec_frame_info fi;
	struct mt5398_vdec_frame *f;

	if (vb->memory != VB2_MEMORY_DMABUF)
		return;
	f = mt5398_vdec_frame_get(vb->planes[0].dbuf, &fi);
	if (!f)
		return;
	if (fi.height >= vp->fmt.height)
		buf->chroma_h = fi.height;
	/*
	 * Scanned out as it is: a picture of the mode's size, or a letterboxed one that the decoder
	 * put in the middle of a black frame of the mode's size (fi.top > 0, 1080p only).
	 */
	if (direct && fi.stride == m->w &&
	    ((fi.width == m->w && vp->fmt.width == m->w &&
	      ALIGN(fi.height, 32) == ALIGN(m->h, 32) && vp->fmt.height == m->h) ||
	     (fi.top && m->h == 1080))) {
		buf->frame = f;
		buf->tiled = fi.luma;
		mt5398_vdec_frame_scanout(f);
	} else {
		mt5398_vdec_frame_put(f);
	}
}

static void vp_buf_queue(struct vb2_buffer *vb)
{
	struct vplane *vp = vb2_get_drv_priv(vb->vb2_queue);
	struct vplane_buf *buf = to_vbuf(vb);
	unsigned long flags;

	buf->t_queued = ktime_get_ns();
	buf->chroma_h = vp->fmt.height;
	buf->frame = NULL;
	if (!native_fmt(vp))
		find_vdec_frame(vp, buf);

	spin_lock_irqsave(&vp->slock, flags);
	vp->n_queued++;
	if (buf->frame) {
		/* nothing to tile: next at the vsync, the newer frame wins */
		if (!slot_empty(&vp->pending)) {
			vp->n_drop++;
			slot_release(vp, &vp->pending, VB2_BUF_STATE_DONE);
		}
		vp->pending.buf = buf;
		vp->pending.scan = -1;
		vp->n_direct++;
		spin_unlock_irqrestore(&vp->slock, flags);
		return;
	}
	list_add_tail(&buf->list, &vp->queued);
	spin_unlock_irqrestore(&vp->slock, flags);
	if (!native_fmt(vp))
		tile_kick(vp);
}

static int vp_start_streaming(struct vb2_queue *q, unsigned int count)
{
	struct vplane *vp = vb2_get_drv_priv(q);
	unsigned long flags;
	int i;

	/* not the sync cancel: back_to_60 waits for vp->lock, held here; it finds us streaming */
	cancel_delayed_work(&vp->back_to_60);
	if (vp->hdmi) {
		/* the stream takes the path back; vplane_hw_setup puts the input clock back */
		vp->hdmi = 0;
		vp->hw_mode = NULL;
	}
	/* the same size as for fmt: only the rate can change */
	vp->mode = pick_mode(vp->fmt.width, vp->fmt.height, fract_mhz(&vp->tpf));
	for (i = 0; i < NSCAN; i++)
		fill_black(vp, vp->scan[i].va);
	place_picture(vp);
	/* fixed while streaming: the work item must not run on two workqueues at once */
	vp->tile_wq = tile_unbound ? vp->wq : system_highpri_wq;
	if (vp->hw_mode != vp->mode)
		vplane_hw_setup(vp, vp->mode, vp->scan[0].dma);

	spin_lock_irqsave(&vp->slock, flags);
	vp->pending.scan = vp->prev.scan = -1;
	vp->shown.scan = 0;		/* black */
	vp->running = true;
	spin_unlock_irqrestore(&vp->slock, flags);
	b2r_show(vp, vp->scan[0].dma);

	vp->desktop = false;
	if (hide_osd)
		mt5398_osd_video_fullscreen(true);
	if (!native_fmt(vp))
		tile_kick(vp);
	return 0;
}

static void vp_stop_streaming(struct vb2_queue *q)
{
	struct vplane *vp = vb2_get_drv_priv(q);
	struct vplane_buf *buf, *tmp;
	unsigned long flags;

	mt5398_osd_video_fullscreen(false);
	vp->desktop = false;

	spin_lock_irqsave(&vp->slock, flags);
	vp->running = false;
	spin_unlock_irqrestore(&vp->slock, flags);
	cancel_work_sync(&vp->tile_work);

	/* black on screen before any buffer goes back; B2R keeps running */
	fill_black(vp, vp->scan[0].va);
	b2r_show(vp, vp->scan[0].dma);
	msleep(70);			/* two vsyncs at 30 Hz */

	spin_lock_irqsave(&vp->slock, flags);
	slot_release(vp, &vp->pending, VB2_BUF_STATE_ERROR);
	slot_release(vp, &vp->shown, VB2_BUF_STATE_ERROR);
	slot_release(vp, &vp->prev, VB2_BUF_STATE_ERROR);
	list_for_each_entry_safe(buf, tmp, &vp->queued, list) {
		list_del(&buf->list);
		buf_done(buf, VB2_BUF_STATE_ERROR);
	}
	spin_unlock_irqrestore(&vp->slock, flags);

	/* the desktop back at 60 Hz, unless this is a seek (stream off, then on again) */
	if (vp->hw_mode && vp->hw_mode->mhz != 60000 && vp->hw_mode->h == 1080)
		schedule_delayed_work(&vp->back_to_60, HZ);
}

static void back_to_60(struct work_struct *work)
{
	struct vplane *vp = container_of(to_delayed_work(work), struct vplane, back_to_60);

	mutex_lock(&vp->lock);
	/* B2R shows scan[0], black, of vp->mode's size, which is 1080p's */
	if (!vb2_is_streaming(&vp->queue) && vp->hw_mode && vp->hw_mode->h == 1080 &&
	    vp->hw_mode != MODE_1080P && vp->mode->h == 1080)
		vplane_hw_setup(vp, MODE_1080P, vp->scan[0].dma);
	mutex_unlock(&vp->lock);
}

/* ---- HDMI ---- */

/* Under lock, not streaming: show HDMI port @port (from 1) in place of B2R. Sleeps. */
static void vplane_hdmi_show(struct vplane *vp, unsigned int port)
{
	const u32 (*w)[2] = vplane_hdmi_port[port - 1];
	unsigned int i;

	cancel_delayed_work(&vp->back_to_60);
	vp->desktop = false;
	if (hide_osd)
		mt5398_osd_video_fullscreen(true);
	for (i = 0; i < VPLANE_HDMI_PORT_WORDS; i++)
		writel(w[i][1], path_reg(vp, w[i][0]));
	writel(1, vp->win[W_CKGEN].va + CKGEN_MAIN_SRC);
	/* as after a B2R mode change: the path measures its new input before the triggers */
	msleep(100);
	for (i = 0; i < ARRAY_SIZE(vplane_path_hdmi); i++)
		writel(vplane_path_hdmi[i][1], path_reg(vp, vplane_path_hdmi[i][0]));
	msleep(50);
	fire_imports(vp);
	vp->hw_mode = NULL;		/* set up for no B2R mode: the next stream sets the path up */
	vp->hdmi = port;
	dev_info(vp->dev, "showing HDMI %u\n", port);
}

/* Under lock, not streaming: back to B2R (black), the desktop on again. Sleeps. */
static void vplane_hdmi_off(struct vplane *vp)
{
	u32 luma = mode_luma(MODE_1080P);

	memset(vp->scan[0].va, 0x10, luma);
	memset(vp->scan[0].va + luma, 0x80, luma / 2);
	vplane_hw_setup(vp, MODE_1080P, vp->scan[0].dma);	/* puts the input clock back too */
	vp->hdmi = 0;
	vp->desktop = false;
	mt5398_osd_video_fullscreen(false);
	dev_info(vp->dev, "HDMI off\n");
}

static ssize_t hdmi_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct vplane *vp = dev_get_drvdata(dev);

	return sysfs_emit(buf, "%u\n", READ_ONCE(vp->hdmi));
}

static ssize_t hdmi_store(struct device *dev, struct device_attribute *attr, const char *buf,
			  size_t count)
{
	struct vplane *vp = dev_get_drvdata(dev);
	unsigned int port;
	int ret;

	ret = kstrtouint(buf, 0, &port);
	if (ret)
		return ret;
	if (port > vp->hdmi_ports)
		return -EINVAL;
	mutex_lock(&vp->lock);
	if (vb2_is_streaming(&vp->queue))
		ret = -EBUSY;
	else if (port && port != vp->hdmi)
		vplane_hdmi_show(vp, port);
	else if (!port && vp->hdmi)
		vplane_hdmi_off(vp);
	mutex_unlock(&vp->lock);
	return ret ?: count;
}
static DEVICE_ATTR_RW(hdmi);

static ssize_t hdmi_ports_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct vplane *vp = dev_get_drvdata(dev);

	return sysfs_emit(buf, "%u\n", vp->hdmi_ports);
}
static DEVICE_ATTR_RO(hdmi_ports);

/*
 * "desktop": 1 shows the OSD (the desktop, opaque) over a playing video or HDMI input, for a
 * page of details; 0 hides it again. The picture keeps playing underneath. A new stream or
 * input starts with it hidden; with neither, the desktop is shown anyway.
 */
static ssize_t desktop_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct vplane *vp = dev_get_drvdata(dev);

	return sysfs_emit(buf, "%u\n", READ_ONCE(vp->desktop));
}

static ssize_t desktop_store(struct device *dev, struct device_attribute *attr,
			     const char *buf, size_t count)
{
	struct vplane *vp = dev_get_drvdata(dev);
	bool on;
	int ret;

	ret = kstrtobool(buf, &on);
	if (ret)
		return ret;
	mutex_lock(&vp->lock);
	if (vb2_is_streaming(&vp->queue) || vp->hdmi) {
		vp->desktop = on;
		mt5398_osd_video_fullscreen(on ? false : hide_osd);
	}
	mutex_unlock(&vp->lock);
	return count;
}
static DEVICE_ATTR_RW(desktop);

static struct attribute *vplane_attrs[] = {
	&dev_attr_hdmi.attr,
	&dev_attr_hdmi_ports.attr,
	&dev_attr_desktop.attr,
	NULL
};
ATTRIBUTE_GROUPS(vplane);

static const struct vb2_ops vp_qops = {
	.queue_setup = vp_queue_setup,
	.buf_prepare = vp_buf_prepare,
	.buf_queue = vp_buf_queue,
	.start_streaming = vp_start_streaming,
	.stop_streaming = vp_stop_streaming,
};

/* ---- V4L2 ---- */

static void fill_fmt(struct v4l2_pix_format_mplane *f, u32 fourcc, u32 w, u32 h)
{
	memset(f->reserved, 0, sizeof(f->reserved));
	f->pixelformat = fourcc;
	f->num_planes = 1;
	/*
	 * Interlaced video with both fields in one buffer, a line of each in turn (MPEG-2 frame
	 * pictures of 1080i and 480i broadcasts), is laid out as a whole frame: it is shown as
	 * one, the two fields woven together (no deinterlacing yet). Separate fields are not.
	 */
	if (f->field != V4L2_FIELD_INTERLACED && f->field != V4L2_FIELD_INTERLACED_TB &&
	    f->field != V4L2_FIELD_INTERLACED_BT)
		f->field = V4L2_FIELD_NONE;
	/* the path converts with its own (LG's 720p) matrix: any colorimetry is taken as given */
	if (f->colorspace == V4L2_COLORSPACE_DEFAULT)
		f->colorspace = V4L2_COLORSPACE_REC709;
	memset(f->plane_fmt[0].reserved, 0, sizeof(f->plane_fmt[0].reserved));
	if (fourcc == V4L2_PIX_FMT_MT5398_TILED) {
		const struct vp_mode *m = pick_mode(w, h, 0);

		f->width = m->w;
		f->height = m->h;
		f->plane_fmt[0].bytesperline = m->w;
		f->plane_fmt[0].sizeimage = mode_luma(m) * 3 / 2;
	} else {
		f->width = clamp_t(u32, ALIGN(w, 2), 64, NV12_MAX_W);
		f->height = clamp_t(u32, ALIGN(h, 2), 64, NV12_MAX_H);
		f->plane_fmt[0].bytesperline = f->width;
		f->plane_fmt[0].sizeimage = f->width * f->height * 3 / 2;
	}
}

static int vp_querycap(struct file *file, void *priv, struct v4l2_capability *cap)
{
	strscpy(cap->driver, DRV_NAME, sizeof(cap->driver));
	strscpy(cap->card, "MT5398 video plane", sizeof(cap->card));
	strscpy(cap->bus_info, "platform:" DRV_NAME, sizeof(cap->bus_info));
	return 0;
}

static int vp_enum_fmt(struct file *file, void *priv, struct v4l2_fmtdesc *f)
{
	static const u32 fmts[] = { V4L2_PIX_FMT_NV12, V4L2_PIX_FMT_MT5398_TILED };

	if (f->index >= ARRAY_SIZE(fmts))
		return -EINVAL;
	f->pixelformat = fmts[f->index];
	if (fmts[f->index] == V4L2_PIX_FMT_MT5398_TILED)
		strscpy(f->description, "MT5398 decoder tiles 64x32", sizeof(f->description));
	return 0;
}

static int vp_g_fmt(struct file *file, void *priv, struct v4l2_format *f)
{
	struct vplane *vp = video_drvdata(file);

	f->fmt.pix_mp = vp->fmt;
	return 0;
}

static int vp_try_fmt(struct file *file, void *priv, struct v4l2_format *f)
{
	struct v4l2_pix_format_mplane *p = &f->fmt.pix_mp;

	fill_fmt(p, p->pixelformat == V4L2_PIX_FMT_MT5398_TILED ? p->pixelformat
								 : V4L2_PIX_FMT_NV12,
		 p->width, p->height);
	return 0;
}

static int vp_s_fmt(struct file *file, void *priv, struct v4l2_format *f)
{
	struct vplane *vp = video_drvdata(file);

	if (vb2_is_busy(&vp->queue))
		return -EBUSY;
	vp_try_fmt(file, priv, f);
	vp->fmt = f->fmt.pix_mp;
	vp->mode = pick_mode(vp->fmt.width, vp->fmt.height, 0);
	vp->tpf = (struct v4l2_fract){ 0, 0 };	/* a new stream: its rate comes with S_PARM */
	/* NV12 is read by the CPU (cached vmalloc, DMABUFs vmapped), MT64 by B2R */
	vp->queue.mem_ops = native_fmt(vp) ? &vb2_dma_contig_memops : &vb2_vmalloc_memops;
	return 0;
}

static int vp_enum_framesizes(struct file *file, void *priv, struct v4l2_frmsizeenum *fs)
{
	if (fs->pixel_format == V4L2_PIX_FMT_MT5398_TILED) {
		if (fs->index >= (allow_1080p ? N_SIZES : 1))
			return -EINVAL;
		fs->type = V4L2_FRMSIZE_TYPE_DISCRETE;
		fs->discrete.width = vp_modes[fs->index].w;
		fs->discrete.height = vp_modes[fs->index].h;
		return 0;
	}
	if (fs->index)
		return -EINVAL;
	if (fs->pixel_format != V4L2_PIX_FMT_NV12)
		return -EINVAL;
	fs->type = V4L2_FRMSIZE_TYPE_STEPWISE;
	fs->stepwise.min_width = 64;
	fs->stepwise.max_width = NV12_MAX_W;
	fs->stepwise.step_width = 2;
	fs->stepwise.min_height = 64;
	fs->stepwise.max_height = NV12_MAX_H;
	fs->stepwise.step_height = 2;
	return 0;
}

/* the frame rate, for the mode at stream start; reported as given (60 Hz if not given) */
static int vp_g_parm(struct file *file, void *priv, struct v4l2_streamparm *a)
{
	struct vplane *vp = video_drvdata(file);

	if (!V4L2_TYPE_IS_OUTPUT(a->type))
		return -EINVAL;
	a->parm.output.capability = V4L2_CAP_TIMEPERFRAME;
	a->parm.output.outputmode = 0;
	a->parm.output.writebuffers = 0;
	a->parm.output.timeperframe = fract_mhz(&vp->tpf) ? vp->tpf : (struct v4l2_fract){ 1, 60 };
	return 0;
}

static int vp_s_parm(struct file *file, void *priv, struct v4l2_streamparm *a)
{
	struct vplane *vp = video_drvdata(file);

	if (!V4L2_TYPE_IS_OUTPUT(a->type))
		return -EINVAL;
	vp->tpf = a->parm.output.timeperframe;
	if (!fract_mhz(&vp->tpf))
		vp->tpf = (struct v4l2_fract){ 0, 0 };
	return vp_g_parm(file, priv, a);
}

static int vp_enum_output(struct file *file, void *priv, struct v4l2_output *out)
{
	if (out->index)
		return -EINVAL;
	strscpy(out->name, "Panel", sizeof(out->name));
	out->type = V4L2_OUTPUT_TYPE_ANALOG;
	return 0;
}

static int vp_g_output(struct file *file, void *priv, unsigned int *i)
{
	*i = 0;
	return 0;
}

static int vp_s_output(struct file *file, void *priv, unsigned int i)
{
	return i ? -EINVAL : 0;
}

static const struct v4l2_ioctl_ops vp_ioctl_ops = {
	.vidioc_querycap = vp_querycap,
	.vidioc_enum_fmt_vid_out = vp_enum_fmt,
	.vidioc_g_fmt_vid_out_mplane = vp_g_fmt,
	.vidioc_try_fmt_vid_out_mplane = vp_try_fmt,
	.vidioc_s_fmt_vid_out_mplane = vp_s_fmt,
	.vidioc_enum_framesizes = vp_enum_framesizes,
	.vidioc_g_parm = vp_g_parm,
	.vidioc_s_parm = vp_s_parm,
	.vidioc_enum_output = vp_enum_output,
	.vidioc_g_output = vp_g_output,
	.vidioc_s_output = vp_s_output,
	.vidioc_reqbufs = vb2_ioctl_reqbufs,
	.vidioc_create_bufs = vb2_ioctl_create_bufs,
	.vidioc_prepare_buf = vb2_ioctl_prepare_buf,
	.vidioc_querybuf = vb2_ioctl_querybuf,
	.vidioc_qbuf = vb2_ioctl_qbuf,
	.vidioc_dqbuf = vb2_ioctl_dqbuf,
	.vidioc_expbuf = vb2_ioctl_expbuf,
	.vidioc_streamon = vb2_ioctl_streamon,
	.vidioc_streamoff = vb2_ioctl_streamoff,
};

static const struct v4l2_file_operations vp_fops = {
	.owner = THIS_MODULE,
	.open = v4l2_fh_open,
	.release = vb2_fop_release,
	.poll = vb2_fop_poll,
	.mmap = vb2_fop_mmap,
	.unlocked_ioctl = video_ioctl2,
};

/* ---- debugfs ---- */

static int stats_show(struct seq_file *m, void *unused)
{
	struct vplane *vp = m->private;
	unsigned long flags;
	u64 irq, flip, drop, tiled, queued, nofree, direct_n, ns, max_ns, lat, lat_max;
	int i;

	spin_lock_irqsave(&vp->slock, flags);
	irq = vp->n_irq;
	flip = vp->n_flip;
	drop = vp->n_drop;
	tiled = vp->n_tiled;
	queued = vp->n_queued;
	nofree = vp->n_nofree;
	direct_n = vp->n_direct;
	ns = vp->tile_ns;
	max_ns = vp->tile_max_ns;
	lat = vp->lat_ns;
	lat_max = vp->lat_max_ns;
	spin_unlock_irqrestore(&vp->slock, flags);
	seq_printf(m, "vsyncs %llu flips %llu tiled %llu dropped %llu tile-us-avg %llu\n",
		   irq, flip, tiled, drop, tiled ? div64_u64(ns, tiled * 1000) : 0);
	/* queued - tiled - dropped... = backlog; lat = buf_queue to the flip showing it */
	seq_printf(m, "queued %llu nofree %llu tile-us-max %llu lat-us-avg %llu lat-us-max %llu "
		   "unbound %d direct %llu\n", queued, nofree, div_u64(max_ns, 1000),
		   flip ? div64_u64(lat, flip * 1000) : 0, div_u64(lat_max, 1000),
		   vp->tile_wq == vp->wq, direct_n);
	seq_puts(m, "scanout");
	for (i = 0; i < NSCAN; i++)
		seq_printf(m, " %pad", &vp->scan[i].dma);
	seq_puts(m, "\n");
	if (!b2r_clocked(vp))
		seq_puts(m, "b2r clock off\n");
	else
		seq_printf(m, "b2r y %08x c %08x status %08x enable %08x, path set up for %s\n",
			   readl(vp->b2r + B2R_Y), readl(vp->b2r + B2R_C),
			   readl(vp->b2r + B2R_STATUS), readl(vp->b2r + B2R_ENABLE),
			   vp->hw_mode ? vp->hw_mode->name : "as left by LG");
	return 0;
}

static int stats_open(struct inode *inode, struct file *file)
{
	return single_open(file, stats_show, inode->i_private);
}

/* any write zeroes the counters ("echo 0 > stats") */
static ssize_t stats_write(struct file *file, const char __user *ubuf, size_t len, loff_t *pos)
{
	struct vplane *vp = ((struct seq_file *)file->private_data)->private;
	unsigned long flags;

	spin_lock_irqsave(&vp->slock, flags);
	vp->n_irq = vp->n_flip = vp->n_drop = vp->n_tiled = vp->n_queued = vp->n_nofree = 0;
	vp->n_direct = 0;
	vp->tile_ns = vp->tile_max_ns = vp->lat_ns = vp->lat_max_ns = 0;
	spin_unlock_irqrestore(&vp->slock, flags);
	return len;
}

static const struct file_operations stats_fops = {
	.owner = THIS_MODULE,
	.open = stats_open,
	.read = seq_read,
	.write = stats_write,
	.llseek = seq_lseek,
	.release = single_release,
};

/* ---- probe ---- */

static void vplane_destroy_wq(void *wq)
{
	destroy_workqueue(wq);
}

/* devm, so it runs after the dmam scanout buffers are freed */
static void vplane_release_mem(void *dev)
{
	of_reserved_mem_device_release(dev);
}

static int vplane_probe(struct platform_device *pdev)
{
	struct device *dev = &pdev->dev;
	const struct vp_mode *m;
	struct video_device *vdev;
	struct vplane *vp;
	struct resource *res;
	unsigned int i;
	int irq, ret;

	vp = devm_kzalloc(dev, sizeof(*vp), GFP_KERNEL);
	if (!vp)
		return -ENOMEM;
	vp->dev = dev;
	mutex_init(&vp->lock);
	spin_lock_init(&vp->slock);
	INIT_LIST_HEAD(&vp->queued);
	INIT_WORK(&vp->tile_work, tile_work);
	INIT_DELAYED_WORK(&vp->back_to_60, back_to_60);
	vp->wq = alloc_workqueue(DRV_NAME, WQ_UNBOUND | WQ_HIGHPRI, 1);
	vp->tile_wq = system_highpri_wq;
	if (!vp->wq)
		return -ENOMEM;
	ret = devm_add_action_or_reset(dev, vplane_destroy_wq, vp->wq);
	if (ret)
		return ret;
	vp->pending.scan = vp->shown.scan = vp->prev.scan = -1;

	vp->b2r = devm_platform_ioremap_resource_byname(pdev, "b2r");
	if (IS_ERR(vp->b2r))
		return PTR_ERR(vp->b2r);
	/* shared with other drivers (CKGEN, the OSD's raster and route words): not requested */
	for (i = 0; i < W_NUM; i++) {
		res = platform_get_resource_byname(pdev, IORESOURCE_MEM, win_names[i]);
		if (!res)
			return dev_err_probe(dev, -EINVAL, "no \"%s\" registers\n", win_names[i]);
		vp->win[i].phys = res->start;
		vp->win[i].size = resource_size(res);
		vp->win[i].va = devm_ioremap(dev, res->start, resource_size(res));
		if (!vp->win[i].va)
			return -ENOMEM;
	}
	for (m = vp_modes; m < vp_modes + ARRAY_SIZE(vp_modes); m++) {
		for (i = 0; i < m->n_path; i++)
			if (!path_reg(vp, m->path[i][0]))
				return dev_err_probe(dev, -EINVAL, "%s path word %08x outside the DT's regs\n",
						     m->name, m->path[i][0]);
		for (i = 0; i < m->n_rate; i++)
			if (!path_reg(vp, m->rate[i][0]))
				return dev_err_probe(dev, -EINVAL, "%s rate word %08x outside the DT's regs\n",
						     m->name, m->rate[i][0]);
	}
	/* HDMI: optional, its two windows and the port count from the DT */
	for (i = W_NUM; i < W_ALL; i++) {
		res = platform_get_resource_byname(pdev, IORESOURCE_MEM, win_names[i]);
		if (!res)
			continue;
		vp->win[i].phys = res->start;
		vp->win[i].size = resource_size(res);
		vp->win[i].va = devm_ioremap(dev, res->start, resource_size(res));
		if (!vp->win[i].va)
			return -ENOMEM;
	}
	if (!of_property_read_u32(dev->of_node, "mediatek,hdmi-ports", &vp->hdmi_ports)) {
		unsigned int p;

		if (vp->hdmi_ports > VPLANE_HDMI_PORTS) {
			dev_warn(dev, "%u HDMI ports, only %u known\n", vp->hdmi_ports, VPLANE_HDMI_PORTS);
			vp->hdmi_ports = VPLANE_HDMI_PORTS;
		}
		for (p = 0; p < vp->hdmi_ports; p++)
			for (i = 0; i < VPLANE_HDMI_PORT_WORDS; i++)
				if (!path_reg(vp, vplane_hdmi_port[p][i][0]))
					vp->hdmi_ports = 0;
		for (i = 0; i < ARRAY_SIZE(vplane_path_hdmi); i++)
			if (!path_reg(vp, vplane_path_hdmi[i][0]))
				vp->hdmi_ports = 0;
		if (!vp->hdmi_ports)
			dev_warn(dev, "HDMI words outside the DT's regs: no HDMI\n");
	}
	if (!path_reg(vp, PDS_IMPORT) || !path_reg(vp, REGEN_IMPORT) || !path_reg(vp, DI_SETRES) ||
	    !path_reg(vp, SCALER_IMPORT) || !path_reg(vp, PSC_SET_DATA) ||
	    vp->win[W_CKGEN].size < 0x398)
		return dev_err_probe(dev, -EINVAL, "trigger or clock words outside the DT's regs\n");

	ret = of_reserved_mem_device_init(dev);
	if (ret)
		return dev_err_probe(dev, ret, "memory-region\n");
	ret = devm_add_action_or_reset(dev, vplane_release_mem, dev);
	if (ret)
		return ret;
	ret = dma_set_mask_and_coherent(dev, DMA_BIT_MASK(32));
	if (ret)
		return ret;
	for (i = 0; i < NSCAN; i++) {
		vp->scan[i].va = dmam_alloc_attrs(dev, VP_MAX_SIZE, &vp->scan[i].dma, GFP_KERNEL,
						  DMA_ATTR_WRITE_COMBINE);
		if (!vp->scan[i].va)
			return -ENOMEM;
	}

	irq = platform_get_irq(pdev, 0);
	if (irq < 0)
		return irq;
	ret = devm_request_irq(dev, irq, vplane_irq, 0, DRV_NAME, vp);
	if (ret)
		return ret;

	fill_fmt(&vp->fmt, V4L2_PIX_FMT_NV12, 1280, 720);
	vp->mode = MODE_720P;
	vp->queue.type = V4L2_BUF_TYPE_VIDEO_OUTPUT_MPLANE;
	/* USERPTR: NV12 straight from a software decoder's memory (vmalloc ops pin and map it) */
	vp->queue.io_modes = VB2_MMAP | VB2_USERPTR | VB2_DMABUF;
	vp->queue.drv_priv = vp;
	vp->queue.buf_struct_size = sizeof(struct vplane_buf);
	vp->queue.ops = &vp_qops;
	vp->queue.mem_ops = &vb2_vmalloc_memops;
	vp->queue.timestamp_flags = V4L2_BUF_FLAG_TIMESTAMP_COPY;
	vp->queue.lock = &vp->lock;
	vp->queue.dev = dev;
	ret = vb2_queue_init(&vp->queue);
	if (ret)
		return ret;

	/* min_buffers: see above */
	v4l2_ctrl_handler_init(&vp->hdl, 1);
	v4l2_ctrl_new_std(&vp->hdl, NULL, V4L2_CID_MIN_BUFFERS_FOR_OUTPUT, 1, 32, 1,
			  clamp(min_buffers, 1u, 32u));
	if (vp->hdl.error) {
		ret = vp->hdl.error;
		v4l2_ctrl_handler_free(&vp->hdl);
		return ret;
	}
	ret = v4l2_device_register(dev, &vp->v4l2);
	if (ret) {
		v4l2_ctrl_handler_free(&vp->hdl);
		return ret;
	}
	vdev = &vp->vdev;
	vdev->ctrl_handler = &vp->hdl;
	strscpy(vdev->name, DRV_NAME, sizeof(vdev->name));
	vdev->fops = &vp_fops;
	vdev->ioctl_ops = &vp_ioctl_ops;
	vdev->release = video_device_release_empty;
	vdev->lock = &vp->lock;
	vdev->queue = &vp->queue;
	vdev->v4l2_dev = &vp->v4l2;
	vdev->vfl_dir = VFL_DIR_TX;
	vdev->device_caps = V4L2_CAP_VIDEO_OUTPUT_MPLANE | V4L2_CAP_STREAMING;
	video_set_drvdata(vdev, vp);
	ret = video_register_device(vdev, VFL_TYPE_VIDEO, -1);
	if (ret) {
		v4l2_device_unregister(&vp->v4l2);
		v4l2_ctrl_handler_free(&vp->hdl);
		return ret;
	}

	platform_set_drvdata(pdev, vp);
	vp->dbg = debugfs_create_dir(DRV_NAME, NULL);
	debugfs_create_file("stats", 0644, vp->dbg, vp, &stats_fops);
	dev_info(dev, "%s, B2R clock %s\n", video_device_node_name(vdev),
		 b2r_clocked(vp) ? "on (LG played a video before the jump)" : "off");
	return 0;
}

static void vplane_remove(struct platform_device *pdev)
{
	struct vplane *vp = platform_get_drvdata(pdev);

	debugfs_remove_recursive(vp->dbg);
	video_unregister_device(&vp->vdev);
	cancel_delayed_work_sync(&vp->back_to_60);
	v4l2_device_unregister(&vp->v4l2);
	v4l2_ctrl_handler_free(&vp->hdl);
	/* B2R would keep reading the scanout buffers, which go with the device */
	if (vp->hw_mode)
		writel(0, vp->b2r + B2R_ENABLE);
}

static const struct of_device_id vplane_of_match[] = {
	{ .compatible = "mediatek,mt5398-vplane" },
	{ }
};
MODULE_DEVICE_TABLE(of, vplane_of_match);

static struct platform_driver vplane_driver = {
	.driver = {
		.name = DRV_NAME,
		.of_match_table = vplane_of_match,
		.dev_groups = vplane_groups,
	},
	.probe = vplane_probe,
	.remove = vplane_remove,
};
module_platform_driver(vplane_driver);

MODULE_DESCRIPTION("MediaTek MT5398 video plane (B2R) V4L2 output");
MODULE_LICENSE("GPL");
