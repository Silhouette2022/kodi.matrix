"""Run from the add-on settings without invoking its directory dispatcher."""
import os
import sys

import xbmc
import xbmcaddon
import xbmcgui
import xbmcvfs

addon = xbmcaddon.Addon('plugin.video.soccer.reviews')
sys.path.insert(0, xbmcvfs.translatePath(os.path.join(
    addon.getAddonInfo('path'), 'resources', 'lib')))
from vpn_settings import choose_country

try:
    choose_country(addon, xbmcgui.Dialog(),
                   lambda message: xbmc.log('Soccer Reviews VPN: ' + message, xbmc.LOGINFO),
                   progress=xbmcgui.DialogProgressBG())
finally:
    # The action closes settings first, so stale settings cannot overwrite the
    # selection. Reopening displays the country just saved by this script.
    addon.openSettings()
