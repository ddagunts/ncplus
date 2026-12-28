# Helpers for rc.local on the stick, loaded by netcast-rclocal (BASH_ENV) before it runs it,
# so an rc.local can use them without defining them. They write /run/ncplus-media.conf,
# which the Media Center (ncplus-media) reads; netcast-rclocal empties it first.

NCPLUS_MEDIA_CONF=${NCPLUS_MEDIA_CONF:-/run/ncplus-media.conf}

# media_center on|off: start the Media Center at boot (on, the default) or not
media_center() {
	case "$1" in
	on|off) printf 'autostart\t%s\n' "$1" >> "$NCPLUS_MEDIA_CONF" ;;
	*) echo "media_center: on or off, not \"$1\"" >&2; return 1 ;;
	esac
}

# media_folder <name> <path>: a folder on its top menu, in order (none: /mnt/share and /mnt)
media_folder() {
	if [ $# -ne 2 ] || [ -z "$1" ] || [ -z "$2" ]; then
		echo 'media_folder: <name> <path> (quote a name with spaces)' >&2; return 1
	fi
	printf 'folder\t%s\t%s\n' "$1" "$2" >> "$NCPLUS_MEDIA_CONF"
}

# media_key <key> <action>: what a key does in the Media Center
#   keys: red green yellow blue, and guide tv favourites
#   actions: backlight (screen off; any key turns it back on), screentimer (screen off after
#            5, 10, 15 or 30 minutes without a key; each press picks the next), visualizer
#            (the next of Bars, Scope, Mirror, Fire, Cycle, Off), exit (to the desktop), home
#            (its top menu), playpause, none
media_key() {
	case "$1" in
	red|green|yellow|blue|guide|tv|favourites) ;;
	*) echo "media_key: no key \"$1\"" >&2; return 1 ;;
	esac
	case "$2" in
	backlight|screentimer|visualizer|exit|home|playpause|none) printf 'key\t%s\t%s\n' "$1" "$2" >> "$NCPLUS_MEDIA_CONF" ;;
	*) echo "media_key: no action \"$2\"" >&2; return 1 ;;
	esac
}

# gpu_driver ddk|open: the GPU stack Kodi is drawn with. ddk, the default: pvrsrvkm and LG's
#   libraries (<stick>/netcast/mainline/pvr/). open, on trial: powervr_sgx, its open microkernel
#   and Mesa (<stick>/netcast/mainline/sgx-open/, third_party/build-sgx-open.sh). One a boot.
gpu_driver() {
	case "$1" in
	ddk|open) printf 'gpu\t%s\n' "$1" >> "$NCPLUS_MEDIA_CONF" ;;
	*) echo "gpu_driver: ddk or open, not \"$1\"" >&2; return 1 ;;
	esac
}
