"""PiNozCam's shared core: what every printer platform uses.

Inference backends, frame sources and buffers, the notification bots and
the settings schema live here. Nothing in this package may import
OctoPrint, Flask or a platform package (octoprint_pinozcam, later the
Klipper and PrusaLink ones); each platform is a thin adapter around it.
"""
