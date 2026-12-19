"""Process-local metadata for the monthly newspaper and member cards."""
from __future__ import annotations

from threading import Lock


class Unavailable(Exception):
    """A safe, user-facing reason to stop a community job."""
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Store:
    def __init__(self):
        self._lock = Lock()
        self._consents = {}
        self._activation = {}
        self._issues = {}
        self._previews = set()
        self._usage = {}
        self._posts = {}

    def consents(self, guild, scope, target=None):
        with self._lock:
            grants = self._consents.get((guild, scope), {})
            if target is None:
                return grants.copy()
            return {target: grants[target]} if target in grants else {}

    def consent(self, guild, member, scopes, now, enable):
        with self._lock:
            for scope in scopes:
                key = guild, scope
                if enable:
                    self._consents.setdefault(key, {}).setdefault(member, now)
                elif key in self._consents:
                    self._consents[key].pop(member, None)

    def activate(self, guild, now):
        with self._lock:
            return self._activation.setdefault(guild, now)

    def retain(self, now):
        with self._lock:
            self._usage = {k: v for k, v in self._usage.items() if v[0] > now - 120 * 86400}
            self._posts = {k: stamp for k, stamp in self._posts.items() if stamp > now - 90 * 86400}

    def news(self, guild, period=None):
        with self._lock:
            if period is None:
                row = max((r for (gid, _), r in self._issues.items() if gid == guild),
                          key=lambda r: r["updated"], default=None)
            else:
                row = self._issues.get((guild, period))
            return dict(row, messages=row["messages"].copy()) if row else None

    def latest_published(self, guild):
        with self._lock:
            return max((period for (gid, period), row in self._issues.items()
                        if gid == guild and row["status"] == "published"), default=None)

    def reserve_news(self, guild, period, destinations, now, *, preview, manual):
        key = guild, period
        with self._lock:
            if preview:
                if key not in self._previews:
                    self._previews.add(key)
                    return
            else:
                row = self._issues.get(key)
                if row is None or (manual and row["status"] in ("held", "partial")):
                    if row is None:
                        row = dict(period=period, messages={}, uncertain=frozenset(), ai_attempts=0)
                        self._issues[key] = row
                    row.update(destinations=tuple(destinations), status="reserved", updated=now, error=None)
                    return
            raise Unavailable("duplicate", "이미 처리한 호예요. !신문 상태에서 확인해 주세요.")

    def use_news_ai(self, guild, period):
        with self._lock:
            row = self._issues.get((guild, period))
            if not row or row["status"] != "reserved" or row["ai_attempts"]:
                return False
            row["ai_attempts"] = 1
            return True

    def transition(self, guild, period, old, new, now, *, error=None):
        with self._lock:
            row = self._issues.get((guild, period))
            if not row or row["status"] != old:
                raise Unavailable("state_changed", "발행 상태가 바뀌어 작업을 중단했어요.")
            row.update(status=new, updated=now, error=error)

    def delivery(self, guild, period, channel, message):
        """A missing message ID means Discord may have accepted the send."""
        with self._lock:
            row = self._issues[guild, period]
            if message is None:
                row["uncertain"] = row["uncertain"] | {channel}
            else:
                row["messages"][channel] = message

    def gate(self, guild, keys, now):
        """Check all cooldowns before reserving either lookup slot."""
        with self._lock:
            for kind, subject, seconds in keys:
                usage = self._usage.get((guild, kind, subject))
                if usage and now - usage[0] < seconds:
                    raise Unavailable("quota_denied", "최근 요청이 있어요. 제한 시간이 지난 뒤 다시 시도해 주세요.")
            for kind, subject, _ in keys:
                if kind.startswith("lookup"):
                    self._usage[guild, kind, subject] = now, 1

    def daily_attempt(self, guild, day, now, limit):
        key = guild, "daily", day
        with self._lock:
            _, count = self._usage.get(key, (now, 0))
            if count >= limit:
                raise Unavailable("quota_denied", "오늘의 서버 분석 한도를 모두 사용했어요.")
            self._usage[key] = now, count + 1

    def finish_lookup(self, guild, requester, target, now):
        with self._lock:
            self._usage[guild, "lookup_request", requester] = now, 1
            self._usage[guild, "lookup_target", target] = now, 1

    def record_post(self, guild, target, requester, channel, message, now, success):
        with self._lock:
            self._posts[guild, target, channel, message] = now
            if success:
                self._usage[guild, "target", target] = now, 1
                self._usage[guild, "requester", requester] = now, 1

    def posts(self, guild, target):
        with self._lock:
            return [(channel, message) for gid, uid, channel, message in self._posts
                    if (gid, uid) == (guild, target)]

    def forget_post(self, guild, target, channel, message):
        with self._lock:
            self._posts.pop((guild, target, channel, message), None)
