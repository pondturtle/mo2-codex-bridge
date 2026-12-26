"""Read-only previews and state-bound apply for explicit mod changes."""
import hmac
import json
import re
import time
from dataclasses import dataclass
from typing import Callable

from .disk_work import defer_disk_read

PREVIEW_LIFETIME_SECONDS = 600


@dataclass(frozen=True)
class ModChangePlan:
    summary: dict
    evidence: dict
    apply: Callable
    crossed_enabled_or_foreign: int | None = None


class ModChangePreviews:
    def __init__(self, operations, key, builders):
        self.ops = operations
        self.key = key
        self.builders = builders

    def _build(self, action, arguments, before, issued, *, resources=None):
        if not isinstance(action, str) or action not in self.builders:
            raise ValueError('Unsupported preview action')
        self.ops.check_game(before)
        plan = self.builders[action](arguments, before, issued, resources)
        observed = self.ops.snapshot(include_version_notices=False, require_all_mods=True)
        if observed['revision'] != before['revision']:
            raise ValueError('MO2 state changed during preview; inspect again')
        signed = {
            'action': action, 'arguments': arguments, 'revision': before['revision'],
            'summary': plan.summary, 'evidence': plan.evidence, 'issued': issued,
        }
        payload = json.dumps(signed, sort_keys=True, ensure_ascii=True, allow_nan=False).encode()
        signature = hmac.digest(self.key, payload, 'sha256').hex()
        return plan, f'{issued:016x}.{signature}'

    def preview(self, params):
        action = params.get('action')
        before = self.ops.snapshot(include_version_notices=False, require_all_mods=True)
        arguments = {key: value for key, value in params.items() if key != 'action'}
        response = {'action': action, 'arguments': arguments,
                    'expected_profile': before['profile'], 'expected_revision': before['revision']}
        if action in ('rename_mod', 'set_mod_active'):
            if action == 'rename_mod' and set(arguments) != {'mod', 'new_name'}:
                raise ValueError('Rename requires mod and new_name')
            # Defer folder manifests and header reads during tracked launches or disk work.
            stopped = {**response, 'plan_token': None, 'expires_in_seconds': None}
            if self.ops.running:
                return {**stopped, 'status': 'deferred', 'reason': 'game_or_tool_running',
                        'blocked_reason': 'A game or MO2-launched tool is running',
                        'message': 'Repeat this preview after the game or tools have closed and launch tracking is clear.',
                        'next_read_only_check': {'action': 'preview_mod_change', 'params': dict(params)}}
            if not self.ops.disk_work.read_available():
                return defer_disk_read({**stopped, 'blocked_reason': 'Another bridge storage operation is active'},
                                       'preview_mod_change', params)
        issued = int(time.monotonic())
        plan, token = self._build(action, arguments, before, issued)
        # Age starts at the signed timestamp, not at delivery. Never promise
        # even one more whole second than remains after potentially slow I/O.
        remaining = int(issued + PREVIEW_LIFETIME_SECONDS - time.monotonic())
        reason = None
        if self.ops.running:
            reason = 'A game or MO2-launched tool is running'
        elif not 0 < remaining <= PREVIEW_LIFETIME_SECONDS:
            reason = 'Preview expired or too close to expiry during planning. No approval token issued.'
        if action == 'place_mod' and plan.crossed_enabled_or_foreign is not None:
            response['crossed_enabled_or_foreign'] = plan.crossed_enabled_or_foreign
        return {
            **response, 'plan_token': None if reason else token,
            'expires_in_seconds': None if reason else remaining,
            'blocked_reason': reason,
            **plan.summary,
        }

    @staticmethod
    def require_current(issued):
        if not 0 <= int(time.monotonic()) - issued < PREVIEW_LIFETIME_SECONDS:
            raise ValueError('The preview expired; preview the exact change again')

    def prepare_apply(self, action, params, before, *, resources=None):
        token = params.get('plan_token')
        if not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{16}\.[a-f0-9]{64}', token):
            raise ValueError('A valid preview plan_token is required; preview the exact change first')
        issued = int(token.split('.')[0], 16)
        self.require_current(issued)
        arguments = {key: value for key, value in params.items()
                     if key not in {'expected_profile', 'expected_revision', 'plan_token'}}
        if action == 'rename_mod' and arguments.pop('acknowledge_shared_folder', None) is not True:
            raise ValueError('Acknowledge the shared mod folder and all-profile rename before applying')
        plan, expected = self._build(action, arguments, before, issued, resources=resources)
        if not hmac.compare_digest(token, expected):
            raise ValueError('The preview is stale or belongs to a different change; preview again')
        if self.ops.running:
            raise ValueError('Close the game or running MO2-launched tools before changing mods')
        if action == 'rename_mod':
            self.ops.check_write_policy()
            self.require_current(issued)
        return plan
