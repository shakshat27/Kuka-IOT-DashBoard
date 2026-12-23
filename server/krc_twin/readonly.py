"""The read-only guarantee, enforced at the point where every OPC UA request leaves this process.

``ReadOnlyClient`` lets through only the service requests needed to connect, browse, read and
subscribe. Anything else (Write, Call, AddNodes, HistoryUpdate, RegisterServer, ...) raises before
a byte is sent, whatever code asked for it. It is an allow-list, so a new service is refused by default.
"""

from __future__ import annotations

from typing import Any

from asyncua import Client

ALLOWED_REQUESTS = frozenset({
    # discovery and session
    "FindServersRequest", "GetEndpointsRequest", "OpenSecureChannelRequest", "CloseSecureChannelRequest",
    "CreateSessionRequest", "ActivateSessionRequest", "CloseSessionRequest",
    # reading
    "BrowseRequest", "BrowseNextRequest", "TranslateBrowsePathsToNodeIdsRequest", "ReadRequest",
    # subscriptions: these create objects in our own session, they do not change the controller
    "CreateSubscriptionRequest", "ModifySubscriptionRequest", "DeleteSubscriptionsRequest",
    "TransferSubscriptionsRequest", "SetPublishingModeRequest", "PublishRequest", "RepublishRequest",
    "CreateMonitoredItemsRequest", "ModifyMonitoredItemsRequest", "DeleteMonitoredItemsRequest",
    "SetMonitoringModeRequest",
})


class ReadOnlyViolation(PermissionError):
    pass


class ReadOnlyClient(Client):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Fail closed: if asyncua renames this internal, refuse to start instead of losing the guard.
        send = getattr(self.uaclient, "_send_request", None)
        if not callable(send):
            raise RuntimeError("cannot install the read-only guard on this asyncua version")

        async def guarded(request: Any, *a: Any, **kw: Any) -> Any:
            name = type(request).__name__
            if name not in ALLOWED_REQUESTS:
                raise ReadOnlyViolation(f"krc-twin is read-only: refused to send {name}")
            return await send(request, *a, **kw)

        self.uaclient._send_request = guarded  # type: ignore[method-assign]
