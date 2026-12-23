/* SPDX-License-Identifier: LGPL-2.1-or-later */
/*
 * netcastsink: GStreamer video sink for the LG NetCast TV's video plane.
 *
 * A bin around v4l2sink on the mt5398-vplane device (found by name in sysfs): decoded video
 * goes straight to the panel's video plane, full screen, and the kernel switches the desktop
 * off while it streams. Without the device (another machine, module not loaded) the bin
 * holds ximagesink instead, so players keep working in a window.
 *
 * Registered twice:
 *   netcastsink    rank PRIMARY + 10, class Sink/Video: autovideosink (gst-play-1.0, ...)
 *                  picks it over the X sinks.
 *   autoimagesink  rank NONE: Parole's default "videosink" setting names this element, which
 *                  GStreamer itself doesn't have (Parole then falls back to ximagesink), so
 *                  Parole uses the video plane with no change to it.
 * GstVideoOverlay calls (the player's X window) are passed to ximagesink and ignored for the
 * video plane, which is always full screen.
 *
 * Environment, for measuring (defaults in brackets):
 *   NETCASTSINK_DEADLINE_MS  v4l2sink processing-deadline and max-lateness [40]
 *   NETCASTSINK_IO_MODE      v4l2sink io-mode, e.g. auto or dmabuf-import [chosen at the first
 *                            caps: dmabuf-import for a V4L2 stateless decoder's (v4l2sl*)
 *                            buffers, else auto]
 *   NETCASTSINK_QOS          0: no QoS events upstream (diagnostic only) [1]
 *   NETCASTSINK_STATS        a file: at each pause or stop, append v4l2sink's rendered and
 *                            dropped (too late) frame counts since the last segment (seek)
 *                            [none; GST_INFO either way]
 */
#include <dirent.h>
#include <stdio.h>
#include <string.h>

#include <gst/gst.h>
#include <gst/video/video.h>
#include <gst/video/videooverlay.h>

#define PACKAGE "netcastsink"
#define VERSION "1.0"
#define PLANE_NAME "mt5398-vplane"
/*
 * A frame reaches the panel after vplane has tiled it (~15 ms at 1080p) and at the next B2R
 * vsync (up to 33 ms at 30 Hz), not when v4l2sink queues it: push buffers that much early, and
 * don't count them late (basesink's default max-lateness is 20 ms) for that delay.
 */
#define DEADLINE_MS 40

#define GST_TYPE_NETCAST_SINK (gst_netcast_sink_get_type())
G_DECLARE_FINAL_TYPE(GstNetcastSink, gst_netcast_sink, GST, NETCAST_SINK, GstBin)

struct _GstNetcastSink {
	GstBin parent;
	GstElement *sink;
	gboolean plane;
	gboolean io_chosen;		/* by the environment, or at the first caps */
};

GST_DEBUG_CATEGORY_STATIC(netcast_debug);
#define GST_CAT_DEFAULT netcast_debug

static void overlay_set_window_handle(GstVideoOverlay *o, guintptr handle)
{
	GstNetcastSink *self = GST_NETCAST_SINK(o);

	if (!self->plane && GST_IS_VIDEO_OVERLAY(self->sink))
		gst_video_overlay_set_window_handle(GST_VIDEO_OVERLAY(self->sink), handle);
}

static void overlay_expose(GstVideoOverlay *o)
{
	GstNetcastSink *self = GST_NETCAST_SINK(o);

	if (!self->plane && GST_IS_VIDEO_OVERLAY(self->sink))
		gst_video_overlay_expose(GST_VIDEO_OVERLAY(self->sink));
}

static void overlay_handle_events(GstVideoOverlay *o, gboolean on)
{
	GstNetcastSink *self = GST_NETCAST_SINK(o);

	if (!self->plane && GST_IS_VIDEO_OVERLAY(self->sink))
		gst_video_overlay_handle_events(GST_VIDEO_OVERLAY(self->sink), on);
}

static void overlay_set_render_rectangle(GstVideoOverlay *o, gint x, gint y, gint w, gint h)
{
	GstNetcastSink *self = GST_NETCAST_SINK(o);

	if (!self->plane && GST_IS_VIDEO_OVERLAY(self->sink))
		gst_video_overlay_set_render_rectangle(GST_VIDEO_OVERLAY(self->sink), x, y, w, h);
}

static void overlay_init(GstVideoOverlayInterface *iface)
{
	iface->set_window_handle = overlay_set_window_handle;
	iface->expose = overlay_expose;
	iface->handle_events = overlay_handle_events;
	iface->set_render_rectangle = overlay_set_render_rectangle;
}

G_DEFINE_TYPE_WITH_CODE(GstNetcastSink, gst_netcast_sink, GST_TYPE_BIN,
			G_IMPLEMENT_INTERFACE(GST_TYPE_VIDEO_OVERLAY, overlay_init))

/* "/dev/videoN" of the video plane, or NULL */
static gchar *find_plane(void)
{
	DIR *d = opendir("/sys/class/video4linux");
	struct dirent *e;
	gchar *dev = NULL;

	if (!d)
		return NULL;
	while (!dev && (e = readdir(d))) {
		gchar *path, *name = NULL;

		if (strncmp(e->d_name, "video", 5))
			continue;
		path = g_strdup_printf("/sys/class/video4linux/%s/name", e->d_name);
		if (g_file_get_contents(path, &name, NULL, NULL) && !strcmp(g_strchomp(name), PLANE_NAME))
			dev = g_strdup_printf("/dev/%s", e->d_name);
		g_free(name);
		g_free(path);
	}
	closedir(d);
	return dev;
}

/* the environment's integer @name, or @def */
static gint64 env_int(const char *name, gint64 def)
{
	const char *v = g_getenv(name);

	return v && *v ? g_ascii_strtoll(v, NULL, 10) : def;
}

static void configure_plane_sink(GstNetcastSink *self, const gchar *dev)
{
	gint64 ms = env_int("NETCASTSINK_DEADLINE_MS", DEADLINE_MS);
	const char *io = g_getenv("NETCASTSINK_IO_MODE");

	/*
	 * io-mode stays auto by default: v4l2sink copies each frame into the device's buffers
	 * (~2 ms at 720p). dmabuf-import would save that for mt5398-vdec's buffers but refuses
	 * the system-memory ones every software decoder produces.
	 */
	g_object_set(self->sink, "device", dev,
		     "processing-deadline", (guint64)(ms * GST_MSECOND),
		     "max-lateness", (gint64)(ms * GST_MSECOND), NULL);
	if (io && *io) {
		gst_util_set_object_arg(G_OBJECT(self->sink), "io-mode", io);
		self->io_chosen = TRUE;
	}
	if (!env_int("NETCASTSINK_QOS", 1))
		g_object_set(self->sink, "qos", FALSE, NULL);
	GST_INFO_OBJECT(self, "deadline %" G_GINT64_FORMAT " ms, io-mode %s", ms,
			io && *io ? io : "chosen at the first caps");
}

/*
 * Colorimetry. mt5398-vplane converts with its own matrix whatever the caps say, but v4l2sink's
 * caps list bt709 first and a V4L2 decoder's caps carry none, so playbin's videoconvert turned
 * SD video (bt601 by default) into bt709: a conversion into system memory for nothing, which
 * dmabuf-import then refuses ("Memory 0 is not of DMABUF": SD MPEG-2 channels didn't play).
 * So the caps this bin offers leave colorimetry open (videoconvert passes the frames on as
 * they are), and caps that come without it get the default for their size before v4l2sink,
 * which wants it fixed, sees them.
 */
static GstCaps *caps_any_colorimetry(GstCaps *caps)
{
	guint i;

	caps = gst_caps_make_writable(caps);
	for (i = 0; i < gst_caps_get_size(caps); i++)
		gst_structure_remove_fields(gst_caps_get_structure(caps, i), "colorimetry",
					    "chroma-site", NULL);
	return gst_caps_simplify(caps);
}

/* fixed raw video caps without colorimetry: a copy with GstVideoInfo's default; else NULL */
static GstCaps *caps_with_colorimetry(GstCaps *caps)
{
	GstVideoInfo info;
	GstCaps *out;
	gchar *c;

	if (!caps || !gst_caps_is_fixed(caps) ||
	    gst_structure_has_field(gst_caps_get_structure(caps, 0), "colorimetry") ||
	    !gst_video_info_from_caps(&info, caps))
		return NULL;
	c = gst_video_colorimetry_to_string(&info.colorimetry);
	if (!c)
		return NULL;
	out = gst_caps_copy(caps);
	gst_caps_set_simple(out, "colorimetry", G_TYPE_STRING, c, NULL);
	g_free(c);
	return out;
}

/*
 * The allocation query on the bin's sink pad. v4l2sink refuses it when the query's caps differ
 * from the caps its pool was set up with, even in fields it doesn't care about. That's always
 * the case behind playbin's videoconvert: the decoder's caps carry no colorimetry and
 * videoconvert (passthrough, forwarding the query unchanged) adds the bt709 v4l2sink offers.
 * The decoder then sees no GstVideoMeta support and, at 1080p (1088 coded lines), copies every
 * frame. v4l2sink handles GstVideoMeta in every io-mode, so say so when it refuses.
 */
static gboolean sink_query(GstPad *pad, GstObject *parent, GstQuery *query)
{
	GstPad *target = gst_ghost_pad_get_target(GST_GHOST_PAD(pad));
	gboolean plane = GST_NETCAST_SINK(parent)->plane, ret = FALSE;
	GstCaps *caps, *with = NULL;

	if (plane && GST_QUERY_TYPE(query) == GST_QUERY_ACCEPT_CAPS) {
		gst_query_parse_accept_caps(query, &caps);
		with = caps_with_colorimetry(caps);
	}
	if (with) {
		/* caps without colorimetry: ask about them as v4l2sink will get them */
		GstQuery *q = gst_query_new_accept_caps(with);
		gboolean ok = FALSE;

		if (target && gst_pad_query(target, q))
			gst_query_parse_accept_caps_result(q, &ok);
		gst_query_set_accept_caps_result(query, ok);
		gst_query_unref(q);
		gst_caps_unref(with);
		ret = TRUE;
	} else if (target) {
		/* what the ghost pad does by default: ask the pad it stands for */
		ret = gst_pad_query(target, query);
	}
	if (target)
		gst_object_unref(target);

	if (plane && ret && GST_QUERY_TYPE(query) == GST_QUERY_CAPS) {
		GstCaps *filter, *res;

		gst_query_parse_caps(query, &filter);
		gst_query_parse_caps_result(query, &res);
		res = caps_any_colorimetry(gst_caps_ref(res));
		if (filter) {
			GstCaps *t = gst_caps_intersect_full(filter, res, GST_CAPS_INTERSECT_FIRST);

			gst_caps_unref(res);
			res = t;
		}
		gst_query_set_caps_result(query, res);
		gst_caps_unref(res);
	}

	if (GST_QUERY_TYPE(query) == GST_QUERY_ALLOCATION && !ret &&
	    GST_NETCAST_SINK(parent)->plane) {
		GST_DEBUG_OBJECT(parent, "v4l2sink refused the allocation query: GstVideoMeta only");
		gst_query_add_allocation_meta(query, GST_VIDEO_META_API_TYPE, NULL);
		ret = TRUE;
	}
	return ret;
}

/*
 * The src pad of the V4L2 stateless decoder (v4l2slh264dec & co.) upstream of @sinkpad, if there
 * is one (a reference), else NULL. Walks upstream through bins (ghost pads) and through elements
 * that pass buffers on (queues, playbin's stream synchronizer and converters: their internal
 * links).
 */
static GstPad *v4l2_decoder_src(GstPad *sinkpad)
{
	GstPad *pad = gst_pad_get_peer(sinkpad);	/* a src pad */
	gboolean found = FALSE;
	int hops;

	for (hops = 0; pad && hops < 32 && !found; hops++) {
		GstPad *next = NULL;

		if (GST_IS_GHOST_PAD(pad)) {
			/* a bin's src pad: on to what it stands for, inside the bin */
			GstPad *internal = GST_PAD(gst_proxy_pad_get_internal(GST_PROXY_PAD(pad)));

			if (internal) {
				next = gst_pad_get_peer(internal);
				gst_object_unref(internal);
			}
		} else {
			GstElement *e = gst_pad_get_parent_element(pad);
			GstIterator *it;
			GValue v = G_VALUE_INIT;

			if (e) {
				GstElementFactory *f = gst_element_get_factory(e);
				const gchar *name = f ? GST_OBJECT_NAME(f) : "";

				GST_DEBUG_OBJECT(sinkpad, "upstream: %s (%s)", GST_OBJECT_NAME(e), name);
				found = g_str_has_prefix(name, "v4l2sl");
				gst_object_unref(e);
			}
			/* through the element: the sink pad this src pad is fed from */
			it = found ? NULL : gst_pad_iterate_internal_links(pad);
			if (it && gst_iterator_next(it, &v) == GST_ITERATOR_OK) {
				next = gst_pad_get_peer(GST_PAD(g_value_get_object(&v)));
				g_value_unset(&v);
			}
			if (it)
				gst_iterator_free(it);
		}
		if (found)
			break;
		gst_object_unref(pad);
		pad = next;
	}
	if (found)
		return pad;
	if (pad)
		gst_object_unref(pad);
	return NULL;
}

/*
 * Do the buffers that come with @caps leave a V4L2 decoder upstream of @pad as they are? Only if
 * the converters in between (playbin's videoconvert and videoscale) pass them through, which they
 * do when the video they put out is the decoder's: they make new ones in system memory otherwise,
 * as for SD channels with non-square pixels (scaled to square ones).
 */
static gboolean decoder_buffers(GstNetcastSink *self, GstPad *pad, GstCaps *caps)
{
	GstPad *src = v4l2_decoder_src(pad);
	GstCaps *dcaps = src ? gst_pad_get_current_caps(src) : NULL;
	GstVideoInfo in, out;
	gboolean same = dcaps && gst_video_info_from_caps(&in, dcaps) &&
			gst_video_info_from_caps(&out, caps) && gst_video_info_is_equal(&in, &out);

	if (src && !same)
		GST_INFO_OBJECT(self, "converted after the V4L2 decoder: %" GST_PTR_FORMAT " -> %"
				GST_PTR_FORMAT, dcaps, caps);
	if (dcaps)
		gst_caps_unref(dcaps);
	if (src)
		gst_object_unref(src);
	return same;
}

/*
 * The first caps: choose v4l2sink's io-mode before it sets up its pool. Behind mt5398-vdec,
 * dmabuf-import hands the decoder's buffers to mt5398-vplane, which then shows the decoder's
 * tiled picture with no copy at all; system memory (software decoders, or a conversion after
 * the decoder) needs auto (a copy).
 */
static gboolean sink_event(GstPad *pad, GstObject *parent, GstEvent *event)
{
	GstNetcastSink *self = GST_NETCAST_SINK(parent);

	if (GST_EVENT_TYPE(event) == GST_EVENT_CAPS && self->plane && !self->io_chosen) {
		GstCaps *caps;
		gboolean hw;

		gst_event_parse_caps(event, &caps);
		hw = decoder_buffers(self, pad, caps);

		gst_util_set_object_arg(G_OBJECT(self->sink), "io-mode", hw ? "dmabuf-import" : "auto");
		self->io_chosen = TRUE;
		GST_INFO_OBJECT(self, "io-mode %s", hw ? "dmabuf-import (the V4L2 decoder's buffers)" : "auto");
	}
	if (GST_EVENT_TYPE(event) == GST_EVENT_CAPS && self->plane) {
		GstCaps *caps, *with;

		gst_event_parse_caps(event, &caps);
		with = caps_with_colorimetry(caps);
		if (with) {
			gst_event_unref(event);
			event = gst_event_new_caps(with);
			gst_caps_unref(with);
		}
	}
	return gst_pad_event_default(pad, parent, event);
}

static void gst_netcast_sink_init(GstNetcastSink *self)
{
	gchar *dev = find_plane();
	GstPad *pad, *ghost;

	if (dev) {
		self->sink = gst_element_factory_make("v4l2sink", NULL);
		if (self->sink) {
			configure_plane_sink(self, dev);
			self->plane = TRUE;
		}
		GST_INFO_OBJECT(self, "video plane %s%s", dev, self->sink ? "" : ", but no v4l2sink");
		g_free(dev);
	}
	if (!self->sink)
		self->sink = gst_element_factory_make("ximagesink", NULL);
	if (!self->sink) {
		GST_ERROR_OBJECT(self, "neither v4l2sink nor ximagesink");
		return;
	}
	gst_bin_add(GST_BIN(self), self->sink);
	pad = gst_element_get_static_pad(self->sink, "sink");
	if (self->plane) {
		/*
		 * System memory only: v4l2sink also offers DMABuf (DMA_DRM) caps, and a decoder that
		 * picks those inside playbin fails ("DMABuf caps negotiated without the mandatory
		 * support of VideoMeta") because playbin's converters sit in between.
		 */
		GstElement *filter = gst_element_factory_make("capsfilter", NULL);
		GstCaps *caps = gst_caps_from_string("video/x-raw");

		g_object_set(filter, "caps", caps, NULL);
		gst_caps_unref(caps);
		gst_bin_add(GST_BIN(self), filter);
		gst_element_link(filter, self->sink);
		gst_object_unref(pad);
		pad = gst_element_get_static_pad(filter, "sink");
	}
	ghost = gst_ghost_pad_new("sink", pad);
	gst_pad_set_query_function(ghost, sink_query);
	gst_pad_set_event_function(ghost, sink_event);
	gst_element_add_pad(GST_ELEMENT(self), ghost);
	gst_object_unref(pad);
	GST_OBJECT_FLAG_SET(self, GST_ELEMENT_FLAG_SINK);
}

/* v4l2sink's counts since it started: frames shown, and frames dropped as too late */
static void log_stats(GstNetcastSink *self)
{
	const char *path = g_getenv("NETCASTSINK_STATS");
	GstStructure *st = NULL;
	guint64 rendered = 0, dropped = 0;
	gdouble rate = 0;
	FILE *f;

	g_object_get(self->sink, "stats", &st, NULL);
	if (!st)
		return;
	gst_structure_get_uint64(st, "rendered", &rendered);
	gst_structure_get_uint64(st, "dropped", &dropped);
	gst_structure_get_double(st, "average-rate", &rate);
	gst_structure_free(st);
	GST_INFO_OBJECT(self, "rendered %" G_GUINT64_FORMAT " dropped %" G_GUINT64_FORMAT
			" average-rate %.2f", rendered, dropped, rate);
	if (path && *path && (f = fopen(path, "a"))) {
		fprintf(f, "rendered %" G_GUINT64_FORMAT " dropped %" G_GUINT64_FORMAT
			" average-rate %.2f\n", rendered, dropped, rate);
		fclose(f);
	}
}

static GstStateChangeReturn gst_netcast_sink_change_state(GstElement *e, GstStateChange t)
{
	GstNetcastSink *self = GST_NETCAST_SINK(e);

	/* basesink zeroes them on its own PLAYING -> PAUSED (and at each new segment) */
	if (t == GST_STATE_CHANGE_PLAYING_TO_PAUSED && self->plane)
		log_stats(self);
	return GST_ELEMENT_CLASS(gst_netcast_sink_parent_class)->change_state(e, t);
}

static GstStaticPadTemplate sink_template =
	GST_STATIC_PAD_TEMPLATE("sink", GST_PAD_SINK, GST_PAD_ALWAYS, GST_STATIC_CAPS("video/x-raw"));

static void gst_netcast_sink_class_init(GstNetcastSinkClass *klass)
{
	GstElementClass *ec = GST_ELEMENT_CLASS(klass);

	ec->change_state = gst_netcast_sink_change_state;
	gst_element_class_add_static_pad_template(ec, &sink_template);
	gst_element_class_set_static_metadata(ec, "NetCast video plane sink", "Sink/Video",
		"Shows video on the LG NetCast TV's video plane (mt5398-vplane), else in an X window",
		"ncplus");
}

static gboolean plugin_init(GstPlugin *plugin)
{
	GST_DEBUG_CATEGORY_INIT(netcast_debug, "netcastsink", 0, "NetCast video plane sink");
	return gst_element_register(plugin, "netcastsink", GST_RANK_PRIMARY + 10, GST_TYPE_NETCAST_SINK) &&
	       gst_element_register(plugin, "autoimagesink", GST_RANK_NONE, GST_TYPE_NETCAST_SINK);
}

GST_PLUGIN_DEFINE(GST_VERSION_MAJOR, GST_VERSION_MINOR, netcastsink,
		  "LG NetCast TV video plane sink", plugin_init, VERSION, "LGPL", PACKAGE,
		  "ncplus")
