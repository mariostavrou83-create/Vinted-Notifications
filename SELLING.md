# Selling on the owner's own Vinted account

Goal: run the MSJ listing, relist and Thursday jobs from this server, with the
owner's computer off, at the same pace a person would work.

## Ground rules

- Uses the Vinted account already saved in Connections. No passwords or cookies
  are stored in this repository.
- One request at a time with random pauses. No proxies, user-agent rotation,
  browser-fingerprint faking or challenge solving. Any security check, warning
  or verification step from Vinted stops the run.
- Daily caps: 4 new listings and 8 relists per weekday, no weekends.
- Drafts first. The owner presses Upload until they choose otherwise.
- An old listing is deleted only right before its replacement is posted.

## Stages

1. **Read-only wardrobe review (this change).** Selling page: reads the
   wardrobe via `GET /api/v2/wardrobe/{user_id}/items` and suggests the
   Thursday action for the 40 oldest live items (10+ favourites Bump, 5 to 9
   drop £1, under 5 relist). Nothing on Vinted is changed.
2. **Listings review page (schema 21).** Claude sends each new listing or
   relist to `POST /api/listings` (bearer token from the `MSJ_IMPORT_TOKEN`
   Railway variable, at least 32 characters) with photos in posting order:
   model shots, item shots, ruler shots last. The owner edits and approves on
   the Listings page. Nothing goes to Vinted yet.
3. Save one draft with photos (`POST /api/v2/photos`,
   `POST /api/v2/item_upload/drafts`), started by the owner.
4. £1 drops after the owner approves the Thursday list
   (`PUT /api/v2/item_upload/items/{id}`).
5. Relists: delete (`POST /api/v2/items/{id}/delete`) right before the
   replacement draft or listing.
6. Scheduled weekday runs within the caps: approved items go live one at a
   time between 6:30pm and 8pm UK time.

Endpoint shapes come from public open-source clients (October 2026) and must
be confirmed live at each stage before the next one is built.
