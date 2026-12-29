"""Single-use confirmation tokens, shared by Telegram and Discord.

A destructive action -- pause, resume, stop -- is only carried out for a
nonce this process issued, in the current print, within the last
CONFIRM_TTL seconds, and that nobody has used yet. The print it was asked
for is kept with it and looked at once more right before the printer is
asked (NotifyMixin._request_action). Both chat backends go
through this one mechanism so neither can evict the other's offer.

While a question is open, alerts skip its chat (notify_all's
respect_confirm). When one ends -- answered, withdrawn, or retired with
the print -- the core's _confirm_resolved hook, if it has one, sends
what it held back (DetectMixin._deliver_held). It is called after
confirm_lock is released, and only from callers that hold no other core
lock; _revoke_confirms, which runs under self.lock, leaves it to the
expiry retry (_confirm_wait).
"""

import secrets
import time


class ConfirmMixin:
    """Mixed into PinozcamPlugin; see the module docstring."""

    CONFIRM_TTL = 60

    def _new_confirm_scope(self):
        """Invalidate every outstanding confirmation. Called per print.

        Bumping the scope is belt and braces next to clearing the dict:
        a reply that was already in flight when the print ended carries
        the old scope and is refused on arrival.
        """
        with self.confirm_lock:
            self.confirm_scope += 1
            self.confirm_tokens.clear()
        self._notify_confirm_resolved()

    def _issue_confirm(self, action, channel, asked=None):
        """Mint a single-use nonce for `action` on `channel`, and return it.
        `asked` is the print that the question is about, by default the one
        that runs now (NotifyMixin._print_now).

        The key is (channel, action), because Telegram and Discord are
        independent conversations. A Stop offered on one must not end the
        question that the user looks at on the other. An open question keeps
        back the alerts of its own channel only (_confirm_pending).

        Within one channel, a second offer for the same action replaces the
        first: pressing Stop twice leaves one live token, not two.
        """
        nonce = secrets.token_urlsafe(8)
        if asked is None:
            # Before confirm_lock: it asks the platform.
            asked = self._print_now()[0]
        with self.confirm_lock:
            self.confirm_tokens[(channel, action)] = (
                nonce, time.monotonic(), self.confirm_scope, asked)
        return nonce

    def _consume_confirm(self, action, nonce, channel):
        """Atomically claim a confirmation. Returns (verdict, asked): "ok",
        "stale" or "expired", and the print the question was about
        (NotifyMixin._print_now) when it is "ok", else None.

        The check and the removal are one critical section on purpose. If
        they were split, two taps that arrive together would both see a
        valid token and both cancel the print.
        """
        key = (channel, action)
        with self.confirm_lock:
            held = self.confirm_tokens.get(key)
            if (not held or not nonce or held[0] != nonce
                    or held[2] != self.confirm_scope):
                return "stale", None
            if time.monotonic() - held[1] > self.CONFIRM_TTL:
                del self.confirm_tokens[key]
                verdict = "expired"
            else:
                del self.confirm_tokens[key]
                verdict = "ok"
        self._notify_confirm_resolved()
        return verdict, held[3] if verdict == "ok" else None

    def _confirm_pending(self, channel):
        """True while a confirmation on `channel` is still answerable.

        Scoped to one channel so a pending Discord question does not
        suppress Telegram alerts. Expired entries are dropped as they are
        seen, so a question the user ignored stops suppressing alerts once
        its TTL passes rather than silencing them until the print ends.
        """
        now = time.monotonic()
        with self.confirm_lock:
            for key, held in list(self.confirm_tokens.items()):
                if now - held[1] > self.CONFIRM_TTL:
                    del self.confirm_tokens[key]
            return any(k[0] == channel for k in self.confirm_tokens)

    def _drop_confirm(self, action, nonce=None, channel=None):
        """Withdraw an offer, so "No" actually revokes the "Yes".

        Otherwise the Yes button stays live for the rest of its TTL, and a
        stray tap could stop a print the user decided to keep. A nonce
        makes it idempotent: the No of one message does not revoke a newer
        offer.
        """
        with self.confirm_lock:
            held = self.confirm_tokens.get((channel, action))
            dropped = bool(held and (nonce is None or held[0] == nonce))
            if dropped:
                del self.confirm_tokens[(channel, action)]
        if dropped:
            self._notify_confirm_resolved()
        return dropped

    def _confirm_wait(self):
        """Seconds until every question open now has expired; 0.0 when
        none is open."""
        now = time.monotonic()
        with self.confirm_lock:
            waits = [self.CONFIRM_TTL - (now - held[1])
                     for held in self.confirm_tokens.values()
                     if held[2] == self.confirm_scope]
        return max([wait for wait in waits if wait > 0], default=0.0)

    def _notify_confirm_resolved(self):
        """Tell the core a question ended. Never under confirm_lock."""
        hook = getattr(self, "_confirm_resolved", None)
        if hook is not None:
            hook()

    def _revoke_confirms(self, channel):
        """Withdraw every offer made on channel.

        For a Save that changes that channel's settings: a Yes drawn under
        the old ones must not stop the print under the new, even from a
        chat that is (again) the configured one.
        """
        with self.confirm_lock:
            for key in [k for k in self.confirm_tokens if k[0] == channel]:
                del self.confirm_tokens[key]
