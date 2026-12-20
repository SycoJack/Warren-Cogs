from .batch import Batch

__red_end_user_data_statement__ = (
    "This cog does not store end user data. It stores only owner "
    "configuration (batch cap, cooldown, per-line timeout, excluded "
    "command names). "
    "Per-user cooldown timestamps are kept in memory only."
)


async def setup(bot):
    await bot.add_cog(Batch(bot))
