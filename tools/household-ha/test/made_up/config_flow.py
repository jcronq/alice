"""Setup with an address and a password, and options that show both again."""
import probatio
from homeassistant import config_entries
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType


def fields(old=None):
    old = old or {}
    return probatio.Schema({
        probatio.Required("host", description={"suggested_value": old.get("host")}): str,
        probatio.Required("access", description={"suggested_value": old.get("access")}):
            TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
        probatio.Optional("pin_for_app", description={"suggested_value": old.get("pin_for_app")}): str,
        probatio.Optional("room", description={"suggested_value": old.get("room")}): str})


class Flow(config_entries.ConfigFlow, domain="made_up"):
    async def async_step_user(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=fields())
        return self.async_create_entry(title="Made-up box", data={}, options=user_input)

    @staticmethod
    def async_get_options_flow(entry):
        return Options()


class Options(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="init", data_schema=fields(self.config_entry.options))
        return self.async_create_entry(data=user_input)
