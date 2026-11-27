from __future__ import annotations

from urllib.parse import urlsplit

import aiohttp

# Fixed, family-friendly reaction art is also available when the image API is down.
REACTIONS = {
    "cuddle": ("cuddle", "1f917"),
    "hug": ("hug", "1f917"),
    "kiss": ("kiss", "1f618"),
    "lick": ("bleh", "1f61b"),
    "nom": ("nom", "1f60b"),
    "pat": ("pat", "1f44b"),
    "poke": ("poke", "1f449"),
    "slap": ("slap", "1f62e"),
    "stare": ("stare", "1f440"),
    "highfive": ("highfive", "1f64c"),
    "bite": ("bite", "1f62c"),
    "greet": ("wave", "1f44b"),
    "punch": ("punch", "1f44a"),
    "handholding": ("handhold", "1f91d"),
    "tickle": ("tickle", "1f606"),
    "kill": ("shoot", "1f635"),
    "hold": ("hug", "1f917"),
    "wave": ("wave", "1f44b"),
    "boop": ("poke", "1f449"),
    "snuggle": ("cuddle", "1f917"),
    "bully": ("baka", "1f61b"),
    "dance": ("dance", "1f389"),
}

FALLBACK = {
    key: f"https://fonts.gstatic.com/s/e/notoemoji/latest/{emoji}/512.gif"
    for key, (_, emoji) in REACTIONS.items()
}


async def reaction_gif(session: aiohttp.ClientSession, action: str) -> str:
    category, _ = REACTIONS[action]
    try:
        async with session.get(
            f"https://nekos.best/api/v2/{category}",
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=4),
        ) as response:
            if response.status == 200:
                data = await response.json()
                url = data["results"][0]["url"]
                if not isinstance(url, str):
                    return FALLBACK[action]
                parts = urlsplit(url)
                if (
                    parts.scheme == "https"
                    and parts.hostname == "nekos.best"
                    and parts.path.startswith(f"/api/v2/{category}/")
                    and parts.path.endswith(".gif")
                ):
                    return url
    except (
        TimeoutError,
        aiohttp.ClientError,
        KeyError,
        IndexError,
        ValueError,
        TypeError,
    ):
        pass
    return FALLBACK[action]
