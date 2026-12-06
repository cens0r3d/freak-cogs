from .bundesliga import Bundesliga


async def setup(bot):
    await bot.add_cog(Bundesliga(bot))
