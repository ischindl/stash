"""A local endpoint records the thinking format its owner stated for its box.

`thinking: off` was implemented as silence: the synthesized provider file omitted the
thinking keys and the argv named no level, which the wire-contract table claimed left the
box exactly as it had been before levels existed. Measured 2026-12-12 (STAS-551), that
claim is wrong on the founder's own box. pi-coding-agent 1.5.2 defaults to thinking ON for
a model that declares reasoning -- a turn that names no level was captured sending
`enable_thinking: true` -- and on a vLLM box that does not honour the top-level
`enable_thinking` shape, `off` expressed as silence bought no silence at all: the intake
probe burned 427 to 600 reasoning tokens of a 600-token budget and returned nothing usable,
while the same box answered with `reasoning_tokens: 0` and 277 to 326 useful tokens once
the request carried `chat_template_kwargs {enable_thinking: false}`.

The stored fact that fixes this is not a level but a FORMAT: which wire knob the box's
off-switch is expressed in. It becomes a sixth key in the local credential doc, required
where the doc is read -- no `doc.get("thinking_format", ...)` anywhere -- alongside the
address, model, window and reasoning level. The two stored values are the enum the service
layer validates: `none` (the owner has stated this box exposes no thinking knob, so the
synthesized file stays key for key as it was before levels existed) and `qwen` (the box
takes `chat_template_kwargs {enable_thinking: ...}`, rendered per lane by the two
renderers this card adds).

A new endpoint states its format at connect: the connect form carries it and the
validator refuses the doc without it, because a format is a fact about the box that
nothing on this machine can detect. This migration carries the rows that were connected
before: they are stamped `none`, which is the honest reading of what they already were --
no legacy row declared a stop-thinking knob anywhere, because no legacy synthesized file
carried one. A row whose owner had saved a verbatim models.json override is READ instead:
the override is the file his turns actually wrote, and if its `providers.local.compat`
declares one of the qwen spellings (`qwen` or `qwen-chat-template`), his box was being
told to stop thinking all along and the row is stamped `qwen`. A compat value outside
those spellings is a loud ValueError naming the row, not a silent `none`: stamping it
would either deny a control his file declares or invent one it does not.

The key is added INSIDE the encrypted doc, so the ciphertext of every local row changes
even where no readable value does -- Fernet's IV is random per encryption, so
re-encrypting an unchanged doc cannot reproduce the old bytes. That is why this
migration's data test asserts the decrypted doc and the untouched address, model and key,
and never compares ciphertext to a remembered value.

`thinking_format` is required when the doc is read, so the backfill is what makes the
new format readable at all. A row it misses fails loud at its next turn instead of
running on a knob nobody stated, which is the failure this card exists to retire.


Revision ID: 0281
Revises: 0280
"""

from __future__ import annotations

import json

import sqlalchemy as sa
from alembic import op

revision = "0281"
down_revision = "0280"
branch_labels = None
depends_on = None

# The compat spellings that name the qwen wire shape, copied from the accepted set the
# pinned pi build (pi-coding-agent 1.5.2) parses -- see
# backend/services/model_provider.PI_QWEN_COMPAT_THINKING_FORMAT for the measurement.
# Anything else the file declares is refused here rather than mapped: this doc carries
# two values and only one of them is a qwen box.
QWEN_COMPAT_SPELLINGS = frozenset({"qwen", "qwen-chat-template"})
# The format stamped for a row whose own effective models.json declared no thinking knob:
# no legacy synthesized file carried one, so `none` is the honest reading of those rows.
# Named through this module in tests so a literal copied there cannot keep passing while
# the stamp changes underneath.
BACKFILL_STAMPED_FORMAT = "none"


def upgrade() -> None:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, secret_enc, models_json_enc FROM user_agent_credentials "
            "WHERE provider = 'local'"
        )
    ).fetchall()
    if not rows:
        # A fresh or empty database never touches the encryption keyring at all, the same
        # reason 0263's name backfill decrypts per row rather than up front.
        return

    from backend.integrations.storage import _decrypt, _encrypt

    for row in rows:
        doc = json.loads(_decrypt(row.secret_enc))
        if "thinking_format" in doc:
            # Already in the new format. This is not an impossible state: a saved override
            # is reset by DELETING the override, which re-synthesizes the doc from the
            # stored values, and a reset done after the new code shipped writes a doc that
            # already carries the key. Re-stamping such a row would overwrite a format its
            # owner had already stated, so the row is left exactly as it is.
            continue

        thinking_format = _declared_format(row, doc)
        doc["thinking_format"] = thinking_format
        bind.execute(
            sa.text("UPDATE user_agent_credentials SET secret_enc = :enc WHERE id = :id"),
            {"enc": _encrypt(json.dumps(doc)), "id": row.id},
        )


def _declared_format(row, doc: dict) -> str:
    """The format this row's own effective models.json already declared, or `none`.

    A row on the synthesized default is asked nothing: no legacy synthesized file carried
    a thinking-format key, so its owner had stated no stop-thinking knob and the honest
    stamp is `none`. A row with a saved override is READ -- the override is the file its
    turns actually wrote, and a `providers.local.compat.thinkingFormat` naming one of the
    qwen spellings means his box was being told to stop thinking all along, so the row is
    carried across as `qwen`. A compat value outside those spellings is a refusal naming
    the row: stamping `none` would deny a control his file declares, and there is no third
    stored value to map it to, so guessing would put an invented knob on the wire with
    his key on it.
    """
    if row.models_json_enc is None:
        return BACKFILL_STAMPED_FORMAT

    from backend.integrations.storage import _decrypt

    try:
        file = json.loads(_decrypt(row.models_json_enc))
        compat = file["providers"]["local"].get("compat") or {}
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(
            f"local endpoint {row.id} stores a models.json override with no readable "
            f"providers.local.compat object: {exc}. Fix that file or reset the override, "
            "then run the upgrade again."
        ) from exc
    if not isinstance(compat, dict):
        raise ValueError(
            f"local endpoint {row.id} stores a models.json override whose "
            f"providers.local.compat is not an object: {compat!r}. Fix that file or reset "
            "the override, then run the upgrade again."
        )
    declared = compat.get("thinkingFormat")
    if declared is None:
        # No format key in the file: the owner declared no stop-thinking knob, so the
        # honest reading of the row is the same stamp a row without an override gets.
        return BACKFILL_STAMPED_FORMAT
    if declared in QWEN_COMPAT_SPELLINGS:
        return "qwen"
    raise ValueError(
        f"local endpoint {row.id} stores a models.json override declaring "
        f"providers.local.compat.thinkingFormat {declared!r}, which is not a qwen "
        "spelling and has no stored equivalent. Remove the key or reset the override, "
        "then run the upgrade again."
    )


def downgrade() -> None:
    # Deliberately a no-op. The code being rolled back ignores an unknown key in the doc,
    # so leaving `thinking_format` in place costs it nothing, while stripping it would
    # throw away the format the endpoint's owner stated for his box -- and re-write every
    # local row's ciphertext for a worse outcome. 0272's downgrade is one-way by kindness
    # and so is this one.
    pass
