# GStreamer on the TV (sourced by login shells; Xsession.d has the same).
# H.264 and MPEG-2 go to the hardware decoder (mt5398-vdec: v4l2slh264dec, v4l2slmpeg2dec, rank
# primary + 1) before the software ones (avdec_h264, avdec_mpeg2video: primary); raised further
# so nothing ranked in between wins.
# Video output: the netcastsink plugin (mt5398-vplane, full screen) is what autovideosink and
# Parole's default "autoimagesink" setting get.
export GST_PLUGIN_FEATURE_RANK=v4l2slh264dec:512,v4l2slmpeg2dec:512
