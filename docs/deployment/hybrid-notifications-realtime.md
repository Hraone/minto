# Hybrid notifications and Trip Chat delivery

## Delivery model

Minto uses Supabase Realtime as the primary in-app update path and retains authenticated Flask polling as a fallback:

- Notification inbox: Realtime INSERT events on public.user_notifications; polling every 15 seconds while Realtime is unavailable and every 60 seconds while connected.
- Trip Chat hub: a separate Chat destination lists every trip conversation the user owns or is an active member of. Outside an open conversation, only aggregate unread counts are fetched every 120 seconds while the page is visible; polling pauses while hidden. No chat WebSocket or message history is loaded on ordinary Trip or Personal pages.
- An open Trip Chat conversation subscribes to Realtime INSERT events on public.trip_chat_messages and loads only incremental history. Authenticated polling remains as a slower fallback when Realtime is unavailable.
- The chat history API continues to fetch only messages newer than the last rendered cursor during background refreshes.
- Web Push is separate from in-app Realtime and can deliver while the browser is closed. Push notification clicks honor same-origin deep links (including Trip Chat).

Realtime clients use the logged-in user's short-lived Supabase access token through GET /api/realtime-token. The endpoint is authenticated and non-cacheable. Refresh tokens and the service-role key are never exposed to the browser. Supabase RLS remains the authorization boundary.

## Supabase migration

Apply these migrations in order if they are not already installed:

1. migrations/user_notifications_inbox.sql
2. trip_chat_migration.sql
3. migrations/hybrid_notifications_realtime.sql

The hybrid migration grants authenticated users SELECT access only to their own notification rows, adds the matching RLS policy, and adds both tables to the supabase_realtime publication. Trip Chat retains its existing member-only SELECT policy.

## Railway configuration

No new Railway secret is required. Realtime uses the existing SUPABASE_URL and SUPABASE_ANON_KEY; Web Push uses the existing VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY, and VAPID_SUBJECT.

The browser loads the Supabase JS v2 client from jsDelivr on pages that use Realtime. If the CDN or WebSocket connection is unavailable, authenticated polling continues.

## Browser push: all Minto alerts

The Profile page now has a master All Minto browser notifications toggle. Enabling it requires an explicit browser permission grant and saves the same browser subscription to the existing daily-expense and Trip Chat subscription tables. It enables the existing account preferences for daily summaries and Trip Chat. Existing per-feature controls remain available. Turning the master switch off removes only the current browser's endpoint; other registered devices remain enabled.

Admin inbox alerts and daily summaries use the daily-expense subscription table; Trip Chat push merges both subscription tables and deduplicates by endpoint. Expired endpoints are removed from the table that supplied them.

## Verification

1. Apply the migrations before deploying.
2. Deploy the feature branch/merge commit to Railway.
3. In Profile, enable All Minto browser notifications on each device/browser that should receive push. The master switch is device-scoped for subscription removal; other devices on the same account are preserved.
4. Open two authenticated sessions. Insert a test inbox notification and send a Trip Chat message.
5. Confirm the inbox and open chat update without waiting for the fallback interval.
6. Disconnect or block the Realtime WebSocket and confirm polling still updates both views.
7. Close the browser/PWA and send a Trip Chat or inbox notification; confirm push arrives and opens the relevant inbox/chat.
8. Confirm a non-member cannot subscribe to or read another trip's chat through RLS.

If the user has not granted browser notification permission, the app cannot force-enable Web Push. The user must enable it explicitly on each device.