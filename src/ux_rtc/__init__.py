"""Calls between browsers for ux-channel: audio, video and data go from browser to browser."""

from ux_dom.plugins import PackageStaticContribution, static_from_package

from ux_rtc.calls import Rtc, attach
from ux_rtc.config import RtcConfig

__all__ = ["Rtc", "RtcConfig", "attach", "script"]


def script() -> PackageStaticContribution:
    """Document plugin that loads ``uxRtc``: ``document.use(ux_rtc.script())``."""
    return static_from_package("ux-rtc", "ux_rtc", ["ux-rtc.js"])
