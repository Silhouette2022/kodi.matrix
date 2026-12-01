"""Country picker shared by the Kodi settings action and offline tests."""
from vpn import available_countries


def choose_country(addon, dialog, log, progress=None):
    try:
        if progress is not None:
            progress.create('Soccer Reviews: OpenVPN', 'Loading countries from VPN Gate...')
        try:
            countries = available_countries()
        finally:
            if progress is not None:
                progress.close()
        current = (addon.getSetting('vpn_country') or 'RO').upper()
        selected = next((index for index, (code, _) in enumerate(countries)
                         if code == current), -1)
        index = dialog.select('Choose VPN country',
                              ['{} ({})'.format(name, code) for code, name in countries],
                              preselect=selected)
        if index < 0:
            return
        code, name = countries[index]
        addon.setSetting('vpn_country', code)
        addon.setSetting('vpn_country_name', name)
        log('Selected country: {} ({})'.format(name, code))
    except Exception as error:
        log('Cannot load or select VPN Gate countries: ' + str(error))
        dialog.notification('Soccer Reviews: OpenVPN',
                            'Could not load countries. See Kodi log.')
