"""Per-tool wording and flags for the generated Bitwarden tools (read by generated.py)."""

NEVER_SERVED = ()
SECRET_TOOLS = {}  # no Public API call returns a password or key in plain text
UNTESTED = True
EMPTY_WRITE_UNKNOWN = True  # an empty 200/201/202 to a change is no confirmation; only a real 204 is
ACK_ID = frozenset(
    {
        "bitwarden_put_public_collections_id",
        "bitwarden_put_public_groups_id",
        "bitwarden_post_public_groups",
        "bitwarden_put_public_members_id",
        "bitwarden_post_public_members",
        "bitwarden_put_public_policies_id",
    }
)
ACK_KEY = "id"
PAGING_PARAMS = (("continuation_token", "continuation_token"),)

_PUT_RESET = "Sends a full replacement: any property left out is reset to its default."
EFFECTS = {
    "bitwarden_put_public_collections_id": f"Changes the collection's external id and group access. {_PUT_RESET} Can be undone by sending the old values again.",
    "bitwarden_delete_public_collections_id": "Permanently deletes the collection. Cannot be undone.",
    "bitwarden_put_public_groups_id": f"Changes the group's name, access and collections. {_PUT_RESET} Can be undone by sending the old values again.",
    "bitwarden_delete_public_groups_id": "Permanently deletes the group and its memberships. Cannot be undone.",
    "bitwarden_put_public_groups_id_member_ids": "Replaces the group's whole member list with memberIds. Can be undone by sending the old list again (read it first with bitwarden_get_public_groups_id_member_ids).",
    "bitwarden_post_public_groups": "Creates a new group in the organization. Can be undone by deleting the group.",
    "bitwarden_put_public_members_id": f"Changes the member's role, access and collections. {_PUT_RESET} Can be undone by sending the old values again.",
    "bitwarden_post_public_members": "Invites a user to the organization by email, which sends them an invitation email. The invitation can be removed again by deleting the member, but the email cannot be recalled.",
    "bitwarden_post_public_organization_import": "Bulk-creates and updates members and groups; with overwriteExisting=true it removes members and groups that are not in the import. Not undoable in one step: removed members must be invited again.",
    "bitwarden_get_public_events": "Returns the organization's audit events (who did what, from which IP address). Sensitive: contains user ids and IP addresses. When the answer carries a continuation token, pass it as continuation_token to get the next page.",
    "bitwarden_get_public_policies_type": "Returns the organization's security policy settings.",
    "bitwarden_get_public_policies": "Returns the organization's security policy settings.",
    "bitwarden_put_public_policies_id": f"Turns an organization security policy on or off and changes its settings; this affects every member. {_PUT_RESET} Can be undone by sending the old values again.",
}


def shape(op, args, data):
    """Events are paged by a continuation token: hand it back under a name the token filter leaves alone."""
    if op["name"] != "bitwarden_get_public_events" or not isinstance(data, dict):
        return None
    import json

    from . import generated

    token = data.get("continuationToken")
    rest = {k: v for k, v in data.items() if k != "continuationToken"}
    out = json.loads(generated.render(rest, frozenset(("continuation_token",))))
    rows = rest.get("data")
    if out.get("truncated") or (isinstance(rows, list) and len(rows) > generated.MAX_ITEMS):  # rows were cut: the token would skip them
        out["next_page"] = {"note": "Some events were cut; narrow start/end to read them. The continuation token is not given because it would skip the cut rows."}
    elif token:
        out["next_page"] = {"continuation_token": token, "note": "Pass this value as continuation_token to get the next page."}
    else:
        out["next_page"] = None
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
