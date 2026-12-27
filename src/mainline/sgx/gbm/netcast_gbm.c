// SPDX-License-Identifier: MIT
/*
 * libgbm.so.1 for LG's PowerVR DDK 1.9 EGL: the part of Mesa's GBM API that a KMS program
 * (Kodi's "gbm" windowing) needs to draw on the SGX544 and show the result itself.
 *
 * A gbm_surface is a netcast_window (src/mainline/sgx/wsegl/netcast_window.h) at its start,
 * with KMS dumb buffers made on the program's DRM fd, so eglCreateWindowSurface(dpy, cfg,
 * (EGLNativeWindowType)surface) goes to our WSEGL, which renders into them; its swap()
 * marks the finished buffer, which gbm_surface_lock_front_buffer() hands out as a gbm_bo.
 * The program then makes a framebuffer of the bo's GEM handle and flips to it (atomic or
 * legacy), and releases it when it is no longer on screen.
 *
 * LG's EGL 1.4 has no EGL_MESA_platform_gbm: programs that fall back to eglGetDisplay() and
 * eglCreateWindowSurface() with the gbm_device / gbm_surface as native handles work (Kodi's
 * CEGLContextUtils does). Only linear XRGB8888 / ARGB8888 buffers. No gbm_bo_create(): the
 * GPU can render only into a window here, and nothing else in Kodi's GUI path needs it.
 *
 * Teardown order matters: our WSEGL wraps the buffers for the GPU, and the GEM objects must
 * outlive the wraps. The kernel closes a dying process's fds in ascending order, so the
 * surface keeps its own duplicate of the DRM fd, numbered above /dev/pvrsrvkm's, and the
 * DRM file (with the GEM objects) goes after the GPU connection.
 *
 * Mesa's gbm.h is MIT; the declarations below are written to match its ABI.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <unistd.h>

#include "../wsegl/netcast_window.h"

#define EXPORT __attribute__((visibility("default")))

#define FOURCC(a, b, c, d) ((uint32_t)(a) | ((uint32_t)(b) << 8) | ((uint32_t)(c) << 16) | ((uint32_t)(d) << 24))
#define GBM_FORMAT_XRGB8888 FOURCC('X', 'R', '2', '4')
#define GBM_FORMAT_ARGB8888 FOURCC('A', 'R', '2', '4')
#define GBM_BO_FORMAT_XRGB8888 0
#define GBM_BO_FORMAT_ARGB8888 1
#define DRM_FORMAT_MOD_LINEAR 0ULL

/* KMS dumb buffers (drm_mode.h), written out: the LG toolchain's headers predate them */
struct create_dumb { uint32_t height, width, bpp, flags, handle, pitch; uint64_t size; };
struct map_dumb { uint32_t handle, pad; uint64_t offset; };
struct destroy_dumb { uint32_t handle; };
#define DRM_IOCTL_MODE_CREATE_DUMB 0xc02064b2u
#define DRM_IOCTL_MODE_MAP_DUMB 0xc01064b3u
#define DRM_IOCTL_MODE_DESTROY_DUMB 0xc00464b4u

#define NBUFFERS 3		/* one on screen, one queued for a flip, one being drawn */
#define HIGH_FD 512		/* our DRM fd duplicate: above the GPU's */

union gbm_bo_handle {
	void *ptr;
	int32_t s32;
	uint32_t u32;
	int64_t s64;
	uint64_t u64;
};

struct gbm_device {
	int fd;			/* the program's */
};

struct gbm_surface;

struct gbm_bo {
	struct gbm_device *dev;
	struct gbm_surface *surf;
	uint32_t width, height, stride, format, handle;
	void *map;
	uint64_t size;
	int locked;
	void *user_data;
	void (*destroy_user_data)(struct gbm_bo *, void *);
};

struct gbm_surface {
	struct netcast_window win;	/* first: the WSEGL's native window */
	struct gbm_device *dev;
	int fd;				/* HIGH_FD duplicate of dev->fd */
	int front;			/* buffer swapped and not yet locked, or -1 */
	struct gbm_bo bo[NBUFFERS];
};

static int debug_on(void)
{
	return getenv("NETCAST_GBM_DEBUG") != NULL;
}

#define dbg(...) do { if (debug_on()) fprintf(stderr, "netcast-gbm: " __VA_ARGS__); } while (0)

/* --- device ---------------------------------------------------------------------------- */

EXPORT struct gbm_device *gbm_create_device(int fd)
{
	struct gbm_device *dev = calloc(1, sizeof(*dev));

	if (!dev)
		return NULL;
	dev->fd = fd;
	dbg("device on fd %d\n", fd);
	return dev;
}

EXPORT void gbm_device_destroy(struct gbm_device *dev)
{
	free(dev);
}

EXPORT int gbm_device_get_fd(struct gbm_device *dev)
{
	return dev->fd;
}

EXPORT const char *gbm_device_get_backend_name(struct gbm_device *dev)
{
	(void)dev;
	return "netcast";
}

static int format_ok(uint32_t format)
{
	return format == GBM_FORMAT_XRGB8888 || format == GBM_FORMAT_ARGB8888 ||
	       format == GBM_BO_FORMAT_XRGB8888 || format == GBM_BO_FORMAT_ARGB8888;
}

static uint32_t fourcc(uint32_t format)
{
	if (format == GBM_BO_FORMAT_XRGB8888)
		return GBM_FORMAT_XRGB8888;
	if (format == GBM_BO_FORMAT_ARGB8888)
		return GBM_FORMAT_ARGB8888;
	return format;
}

EXPORT int gbm_device_is_format_supported(struct gbm_device *dev, uint32_t format, uint32_t usage)
{
	(void)dev; (void)usage;
	return format_ok(format);
}

EXPORT int gbm_device_get_format_modifier_plane_count(struct gbm_device *dev, uint32_t format,
						      uint64_t modifier)
{
	(void)dev;
	return format_ok(format) && modifier == DRM_FORMAT_MOD_LINEAR ? 1 : -1;
}

/* --- surface --------------------------------------------------------------------------- */

static void surface_swap(void *priv, unsigned int n)
{
	struct gbm_surface *s = priv;

	if (s->front >= 0)
		dbg("buffer %d swapped over unlocked %d\n", n, s->front);
	s->front = (int)n;
}

static void free_buffers(struct gbm_surface *s)
{
	unsigned int i;

	for (i = 0; i < NBUFFERS; i++) {
		struct gbm_bo *bo = &s->bo[i];
		struct destroy_dumb d = { bo->handle };

		if (bo->destroy_user_data)
			bo->destroy_user_data(bo, bo->user_data);
		bo->destroy_user_data = NULL;
		if (bo->map)
			munmap(bo->map, bo->size);
		bo->map = NULL;
		if (bo->handle)
			ioctl(s->fd, DRM_IOCTL_MODE_DESTROY_DUMB, &d);
		bo->handle = 0;
	}
}

EXPORT struct gbm_surface *gbm_surface_create(struct gbm_device *dev, uint32_t width,
					      uint32_t height, uint32_t format, uint32_t flags)
{
	struct gbm_surface *s;
	uint32_t w32 = (width + 31) & ~31u;	/* the WSEGL wants a stride of 32 pixels */
	unsigned int i;

	(void)flags;
	if (!format_ok(format) || !width || !height) {
		dbg("surface %ux%u format %08x refused\n", width, height, format);
		errno = EINVAL;
		return NULL;
	}
	s = calloc(1, sizeof(*s));
	if (!s)
		return NULL;
	s->dev = dev;
	s->front = -1;
	s->fd = fcntl(dev->fd, F_DUPFD_CLOEXEC, HIGH_FD);
	if (s->fd < 0) {
		free(s);
		return NULL;
	}
	for (i = 0; i < NBUFFERS; i++) {
		struct gbm_bo *bo = &s->bo[i];
		struct create_dumb c = { .height = height, .width = w32, .bpp = 32 };
		struct map_dumb m;

		if (ioctl(s->fd, DRM_IOCTL_MODE_CREATE_DUMB, &c)) {
			dbg("CREATE_DUMB %ux%u: %s\n", w32, height, strerror(errno));
			goto fail;
		}
		bo->handle = c.handle;
		bo->size = c.size;
		bo->stride = c.pitch;
		if (c.pitch != w32 * 4) {
			dbg("pitch %u for width %u: the WSEGL can't take it\n", c.pitch, w32);
			goto fail;
		}
		memset(&m, 0, sizeof(m));
		m.handle = c.handle;
		if (ioctl(s->fd, DRM_IOCTL_MODE_MAP_DUMB, &m)) {
			dbg("MAP_DUMB: %s\n", strerror(errno));
			goto fail;
		}
		bo->map = mmap(NULL, c.size, PROT_READ | PROT_WRITE, MAP_SHARED, s->fd, m.offset);
		if (bo->map == MAP_FAILED) {
			bo->map = NULL;
			dbg("mmap: %s\n", strerror(errno));
			goto fail;
		}
		bo->dev = dev;
		bo->surf = s;
		bo->width = width;
		bo->height = height;
		bo->format = fourcc(format);
		s->win.map[i] = bo->map;
	}
	s->win.magic = NETCAST_WINDOW_MAGIC;
	s->win.width = width;
	s->win.height = height;
	s->win.stride = w32;
	s->win.nbuffers = NBUFFERS;
	s->win.size = (unsigned int)s->bo[0].size;
	s->win.swap = surface_swap;
	s->win.priv = s;
	dbg("surface %ux%u %.4s, %d buffers of %u bytes, fd %d\n", width, height,
	    (const char *)&s->bo[0].format, NBUFFERS, s->win.size, s->fd);
	return s;
fail:
	free_buffers(s);
	close(s->fd);
	free(s);
	errno = ENOMEM;
	return NULL;
}

EXPORT struct gbm_surface *gbm_surface_create_with_modifiers(struct gbm_device *dev, uint32_t width,
							     uint32_t height, uint32_t format,
							     const uint64_t *modifiers,
							     const unsigned int count)
{
	unsigned int i;

	for (i = 0; i < count; i++)
		if (modifiers[i] == DRM_FORMAT_MOD_LINEAR)
			return gbm_surface_create(dev, width, height, format, 0);
	dbg("surface with modifiers: none linear\n");
	errno = ENOSYS;
	return NULL;
}

EXPORT struct gbm_surface *gbm_surface_create_with_modifiers2(struct gbm_device *dev, uint32_t width,
							      uint32_t height, uint32_t format,
							      const uint64_t *modifiers,
							      const unsigned int count, uint32_t flags)
{
	(void)flags;
	return gbm_surface_create_with_modifiers(dev, width, height, format, modifiers, count);
}

EXPORT void gbm_surface_destroy(struct gbm_surface *s)
{
	if (!s)
		return;
	free_buffers(s);
	close(s->fd);
	free(s);
}

EXPORT struct gbm_bo *gbm_surface_lock_front_buffer(struct gbm_surface *s)
{
	struct gbm_bo *bo;

	if (s->front < 0) {
		dbg("lock_front_buffer before a swap\n");
		return NULL;
	}
	bo = &s->bo[s->front];
	if (bo->locked)
		dbg("buffer %d locked twice\n", s->front);
	bo->locked = 1;
	s->front = -1;
	return bo;
}

EXPORT void gbm_surface_release_buffer(struct gbm_surface *s, struct gbm_bo *bo)
{
	(void)s;
	if (bo)
		bo->locked = 0;
}

/*
 * The WSEGL draws into the buffers in turn, whatever is locked: a program that holds at most
 * NBUFFERS - 1 of them (one on screen, one waiting for its flip) never sees one drawn over.
 */
EXPORT int gbm_surface_has_free_buffers(struct gbm_surface *s)
{
	unsigned int i, locked = 0;

	for (i = 0; i < NBUFFERS; i++)
		locked += s->bo[i].locked;
	return locked < NBUFFERS - 1;
}

/* --- buffer objects -------------------------------------------------------------------- */

EXPORT struct gbm_bo *gbm_bo_create(struct gbm_device *dev, uint32_t width, uint32_t height,
				    uint32_t format, uint32_t flags)
{
	(void)dev; (void)width; (void)height; (void)format; (void)flags;
	dbg("gbm_bo_create: not supported\n");
	errno = ENOSYS;
	return NULL;
}

EXPORT struct gbm_bo *gbm_bo_create_with_modifiers(struct gbm_device *dev, uint32_t width,
						   uint32_t height, uint32_t format,
						   const uint64_t *modifiers, const unsigned int count)
{
	(void)modifiers; (void)count;
	return gbm_bo_create(dev, width, height, format, 0);
}

EXPORT struct gbm_bo *gbm_bo_create_with_modifiers2(struct gbm_device *dev, uint32_t width,
						    uint32_t height, uint32_t format,
						    const uint64_t *modifiers, const unsigned int count,
						    uint32_t flags)
{
	(void)modifiers; (void)count;
	return gbm_bo_create(dev, width, height, format, flags);
}

EXPORT struct gbm_bo *gbm_bo_import(struct gbm_device *dev, uint32_t type, void *buffer, uint32_t usage)
{
	(void)dev; (void)type; (void)buffer; (void)usage;
	errno = ENOSYS;
	return NULL;
}

EXPORT void gbm_bo_destroy(struct gbm_bo *bo)
{
	(void)bo;		/* surface buffers go with their surface */
}

EXPORT struct gbm_device *gbm_bo_get_device(struct gbm_bo *bo) { return bo->dev; }
EXPORT uint32_t gbm_bo_get_width(struct gbm_bo *bo) { return bo->width; }
EXPORT uint32_t gbm_bo_get_height(struct gbm_bo *bo) { return bo->height; }
EXPORT uint32_t gbm_bo_get_stride(struct gbm_bo *bo) { return bo->stride; }
EXPORT uint32_t gbm_bo_get_format(struct gbm_bo *bo) { return bo->format; }
EXPORT uint32_t gbm_bo_get_bpp(struct gbm_bo *bo) { (void)bo; return 32; }
EXPORT int gbm_bo_get_plane_count(struct gbm_bo *bo) { (void)bo; return 1; }
EXPORT uint64_t gbm_bo_get_modifier(struct gbm_bo *bo) { (void)bo; return DRM_FORMAT_MOD_LINEAR; }

EXPORT uint32_t gbm_bo_get_offset(struct gbm_bo *bo, int plane)
{
	(void)bo; (void)plane;
	return 0;
}

EXPORT uint32_t gbm_bo_get_stride_for_plane(struct gbm_bo *bo, int plane)
{
	return plane == 0 ? bo->stride : 0;
}

EXPORT union gbm_bo_handle gbm_bo_get_handle(struct gbm_bo *bo)
{
	union gbm_bo_handle h;

	h.u64 = 0;
	h.u32 = bo->handle;
	return h;
}

EXPORT union gbm_bo_handle gbm_bo_get_handle_for_plane(struct gbm_bo *bo, int plane)
{
	union gbm_bo_handle h;

	h.u64 = 0;
	if (plane == 0)
		h.u32 = bo->handle;
	else
		h.s32 = -1;
	return h;
}

EXPORT int gbm_bo_get_fd(struct gbm_bo *bo)
{
	(void)bo;
	errno = ENOSYS;		/* no PRIME export needed for scan-out on the same fd */
	return -1;
}

EXPORT int gbm_bo_get_fd_for_plane(struct gbm_bo *bo, int plane)
{
	(void)plane;
	return gbm_bo_get_fd(bo);
}

EXPORT void gbm_bo_set_user_data(struct gbm_bo *bo, void *data,
				 void (*destroy_user_data)(struct gbm_bo *, void *))
{
	bo->user_data = data;
	bo->destroy_user_data = destroy_user_data;
}

EXPORT void *gbm_bo_get_user_data(struct gbm_bo *bo)
{
	return bo->user_data;
}

EXPORT void *gbm_bo_map(struct gbm_bo *bo, uint32_t x, uint32_t y, uint32_t width, uint32_t height,
			uint32_t flags, uint32_t *stride, void **map_data)
{
	(void)width; (void)height; (void)flags;
	*stride = bo->stride;
	*map_data = NULL;
	return (char *)bo->map + y * bo->stride + x * 4;
}

EXPORT void gbm_bo_unmap(struct gbm_bo *bo, void *map_data)
{
	(void)bo; (void)map_data;
}

EXPORT int gbm_bo_write(struct gbm_bo *bo, const void *buf, size_t count)
{
	if (count > bo->size)
		return -1;
	memcpy(bo->map, buf, count);
	return 0;
}

EXPORT char *gbm_format_get_name(uint32_t format, char desc[5])
{
	memcpy(desc, &format, 4);
	desc[4] = 0;
	return desc;
}
