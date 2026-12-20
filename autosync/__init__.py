from .autosync import AutoSync

__red_end_user_data_statement__ = (
    "This cog does not store end user data. It stores only the "
    "last sync stamp, timestamp and result text, the names/types "
    "of app commands it has seen (so owner-disabled commands stay "
    "disabled), owner package filters and enable-policy "
    "settings, a transient sync journal (command names/types "
    "only, cleared after each sync), and the last five "
    "sanitized sync error records (phase, error class, "
    "redacted message). Host logs record phase and error "
    "class only, never exception text; host log retention "
    "is governed by the host/Red logging setup and is "
    "separate from the cog's bounded error history."
)


async def setup(bot):
    await bot.add_cog(AutoSync(bot))
