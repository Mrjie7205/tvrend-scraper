"""Amazon 站点明确拒绝或要求延期时记录不含 URL 的冷却凭证。"""

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
from urllib.parse import urlsplit


def retry_until(status, retry_after, observed):
    if status not in (401, 403, 429) and not (status == 503 and retry_after):
        return None
    # 明确拒绝后至少冷却一天；上游给出更长 Retry-After 时服从其时间。
    floor = observed + (
        timedelta(hours=24) if status in (401, 403) or not retry_after else timedelta(hours=3)
    )
    try:
        value = str(retry_after or "").strip()
        requested = (
            observed + timedelta(seconds=int(value))
            if value.isascii() and value.isdigit()
            else parsedate_to_datetime(value).astimezone(UTC)
        )
    except (ValueError, TypeError, OverflowError):
        requested = (
            datetime.max.replace(tzinfo=UTC)
            if value.isascii() and value.isdigit()
            else observed + timedelta(days=1)
        )
    return max(floor, requested)


def observe(context, market_url, filename):
    host = (urlsplit(market_url).hostname or "").removeprefix("www.")
    destination = Path(filename)

    async def on_response(response):
        if (urlsplit(response.url).hostname or "").removeprefix(
            "www."
        ) != host or response.request.resource_type not in ("document", "xhr", "fetch"):
            return
        observed = datetime.now(UTC)
        end = retry_until(response.status, response.headers.get("retry-after"), observed)
        if end is None:
            return
        # 只写本次最严的限制，不保存任何请求头、URL、邮编或会话数据。
        first = not destination.exists()
        if first or end.isoformat() > json.loads(destination.read_bytes())["notBefore"]:
            destination.write_text(
                json.dumps(
                    {
                        "status": response.status,
                        "observedAt": observed.isoformat(),
                        "notBefore": end.isoformat(),
                    }
                )
                + "\n",
                encoding="utf-8",
            )
        if first:
            await context.close()

    context.on("response", on_response)
