"""A device that doesn't exist, whose settings contain a password. Only for real-ha.sh."""


async def async_setup_entry(hass, entry):
    return True


async def async_unload_entry(hass, entry):
    return True
