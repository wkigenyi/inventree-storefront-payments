# InvenTree storefront payments

An InvenTree plugin that connects InvenTree's sales orders to the payment gateway, for a storefront. It keeps the
gateway's address and keys, asks the gateway for payments on behalf of the people signed in to the storefront, and
receives the gateway's reports. New details are tested end to end before they are used, so a connection that is saved is
one that works.

The storefront needs no keys and no setup of its own, so one storefront can serve any number of InvenTree servers.

It needs a gateway with `GET /api/v1/capabilities` and `GET /api/v1/webhooks/{id}`, and a storefront that works through
it (see [What the storefront does](#what-the-storefront-does)).

**Coming from 0.1?** There the storefront read the keys and got the webhooks. After updating, payments are off until a
superuser enters all the details again, and the webhook URL at the gateway has to be changed (steps 5 and 6).

## Set up

1. Install it: in InvenTree under **Plugins**, or put its Git address in `plugins.txt`. Activate it.
2. In the system settings, switch on **Enable URL integration**. Restart InvenTree and its worker.
3. Set InvenTree's **default currency** to the one you sell in. UGX has to be added to **Supported currencies** first.
4. Create a user that payments are recorded as when nobody is signed in: not a superuser, in a group with these rights:
   sales orders (view, add, change, delete) and stock (view, change). It needs no API token.
5. At the gateway, set the merchant's webhook URL to `https://<inventree>/plugin/storefront-payments/webhook/`.
6. As a superuser, open the storefront's payment settings, or `/plugin/storefront-payments/` on the InvenTree server,
   enter the details and choose **Test and save**.

The gateway and the storefront have to reach InvenTree at the address entered: over the internet, with https, unless they
all are on one local network.

## What is tested

In this order; the first failure stops the rest, and nothing is changed: the gateway accepts the key; it is TEST or LIVE as
chosen; the gateway takes InvenTree's default currency; there is a way to pay; the storefront's user has its rights; the
storefront reaches this InvenTree and can work as that user; the gateway's webhook URL is this plugin's; a real test
webhook arrives and its signature is right.

## Safety

- The details are encrypted (Fernet) with a key derived from InvenTree's `SECRET_KEY`. A database backup alone doesn't
  reveal them. If `SECRET_KEY` changes, enter them again.
- Only superusers set the connection up. InvenTree's own settings API can't change it, for staff or superusers.
- The secrets never leave InvenTree, except to the gateway. People see the last four characters.
- **People's own rights count**, checked here, not in the storefront. Looking needs the right to view sales orders,
  asking for a payment to change them, and **giving money back to delete them**. Superusers may do all of it.
- A payment is only asked for an order here that isn't cancelled, in its currency, and for at most what it costs. A card
  payer is only sent back to the storefront's address. Only the calls below are passed on.
- Reports are only believed with the gateway's signature, made in the last five minutes.
- InvenTree's background worker has to run: it records the payments. Reports that come while it is stopped wait for it.
- To have a report recorded, the plugin makes an API token of the connection's user, sends it to the storefront's
  address over https, and deletes it when the storefront has answered. That address is a superuser's choice: enter only
  a storefront you trust, as you do when you sign in to it.
- A value changed in the database can't be opened. The state is then `LOCKED`, and no payments are taken.
- Switching the plugin off takes its addresses away: InvenTree then redirects to its own page. After switching it on or
  off, restart InvenTree: its processes notice the change one by one, and until then some requests still redirect.

## Addresses

Under `/plugin/storefront-payments/`.

| | Who | |
| --- | --- | --- |
| `GET` (the page) | superuser | |
| `GET status/` | superuser | the state, without secrets |
| `POST connect/` | superuser | tests new details and saves them: `200` saved, `400` wrong details (`errors` by field), `409` another test is running, `422` a check failed (`checks`) |
| `POST test/` | superuser | tests the connection in use |
| `DELETE connection/` | superuser | removes it: payments are off |
| `GET summary/` | anyone signed in | whether payments can be taken, see below |
| `POST gateway/` | by their rights | asks the gateway something, see below |
| `POST webhook/` | the gateway, by its signature | `2xx` when it is done with, otherwise the gateway sends it again later |

## What the storefront does

It calls InvenTree as the person signed in to it, with their API token.

**Whether payments can be taken:** `GET summary/`

```json
{"state": "CONNECTED", "removed": false,
 "connection": {"id": "…", "merchantCode": "shop", "environment": "TEST", "storefrontUrl": "https://shop.example.com"},
 "shop": {"enabled": true}}
```

- `state`: `CONNECTED`, `NOT_CONNECTED` (`removed` when there was a connection before) or `LOCKED`. Only `CONNECTED`
  takes payments.
- `shop`: whether the [public shop](#the-public-shop) is on. Missing before 0.3.
- **A redirect, or a page in place of JSON:** ask InvenTree's `GET /api/plugins/storefront-payments/` with the same token.
  `404`: never installed. `active: false`: switched off, so no payments, and never simulated ones. `active: true`:
  InvenTree is still catching up, or has version 0.1.

**Asking the gateway:** `POST gateway/` with `{"method", "path", "query", "body", "key"}`, where `key` is a refund's
Idempotency-Key (payments use their `merchantReference`). It passes on:

| | Right on sales orders |
| --- | --- |
| `GET /api/v1/capabilities` | view |
| `GET /api/v1/payments?merchantReference=`, `GET /api/v1/checkout-sessions?merchantReference=` | view |
| `POST /api/v1/payments`, `POST /api/v1/checkout-sessions`, `POST /api/v1/checkout-sessions/{id}/cancel` | change |
| `GET /api/v1/payments/{id}/refunds` | view |
| `POST /api/v1/payments/{id}/refunds` | delete |

- The answer is `200 {"status", "body"}` with what the gateway answered, so its `401` isn't mistaken for InvenTree's.
  The plugin refuses in the same form, with the codes `ORDER_NOT_FOUND`, `ORDER_CANCELLED`, `ORDER_CURRENCY`,
  `ORDER_AMOUNT`, `RETURN_ADDRESS` and `KEY_MISSING`.
- `400`: not in the table. `403`: no right. `409`: not connected. `502`: the gateway didn't answer, so whatever was
  asked may or may not have happened: ask again with the same key.
- A payment's `merchantReference` is the sales order's reference and `-MM1`, `-QR1` or `-WEB1` with any number; a
  checkout session's tries add `-1`, `-2`….

**Two public addresses of its own**, for the plugin. Both get `server`, this InvenTree's address, and `token`, an API token
that works until the answer:

- `POST /api/sales/payments/connection-check`, body `{"server", "token"}`: ask that server who the token's user is
  (`GET /api/user/me/`), and answer `200 {"username"}`.
- `POST /api/sales/payments/report`, body `{"server", "token", "reference", "session"}`: the gateway reported the payment
  with this `merchantReference` (and checkout session, or null). Ask the gateway about it through `gateway/` with this
  token, record it, and answer `200`; or `202` when it is recorded but the sale isn't finished, such as stock that
  InvenTree still ships. Don't wait for that long: InvenTree's worker can be the one waiting for this answer. After
  `202` it is sent again within a minute, then less and less often; after anything else, after 1 and 5 minutes, half an
  hour, 2, 6 and 12 hours. It can come twice, and out of order.
  Keep neither the token nor anything read with it.

## The public shop

For an online shop that people visit without signing in. It is off until a superuser switches it on, on the plugin's page.
So far it is a catalogue to look at: orders and payments from it are still to come.

**What is in it:** active, salable parts with the tag `shop` and a sale price in InvenTree's default currency (or in one
InvenTree has an exchange rate for). Templates are left out. The page lists tagged parts that aren't shown, and why.

Under `/plugin/storefront-payments/shop/`. Every address but the last answers `404` while the shop is off.

| | Who | |
| --- | --- | --- |
| `GET info/` | anyone | `name`, `currency`, `phone`, `email` |
| `GET products/` | anyone | `?search=&category=&sort=name\|price-asc\|price-desc&page=&pageSize=` (24, at most 100); answers `products`, `total`, `page`, `pageCount`, `categories` |
| `GET products/{id}/` | anyone | one product |
| `GET images/{id}/` | anyone | its main image; `?size=small` for 256 pixels |
| `GET`, `PUT settings/` | superuser | `enabled`, `name`, `phone`, `email`, `lowStock`; what isn't sent stays |

```json
{"id": 7, "name": "Coffee", "description": "…", "category": {"id": 2, "name": "Drinks"}, "units": "",
 "image": {"full": "images/7/?v=1f…", "small": "images/7/?v=1f…&size=small"},
 "prices": [{"quantity": 1, "price": 12000}, {"quantity": 10, "price": 11000}], "stock": {"state": "LOW", "left": 3}}
```

- **Nothing else of a part is shown**: no internal number, cost, supplier, location, notes, parameters or exact stock.
  `stock` is `IN_STOCK`, `LOW` with the number left, or `OUT`. Keywords help the search but are not shown.
- **Stock** leaves out what is promised to sales and build orders, what has expired (unless InvenTree sells expired
  stock), and items with serial numbers, which somebody has to choose.
- **`prices`** hold from their quantity up; below the first one, the first one holds.
- **Images** are relative to `shop/`. JPEG, PNG, WebP and GIF only: an SVG can hold a script.
- **Delay:** changes show within half a minute, images within an hour unless replaced. Switching off works at once.
- **Limit:** 1,200 requests a minute per address. A shop's server should keep what it reads for a minute.

## Development

```sh
sh run-tests.sh       # runs the tests inside an InvenTree container; needs only Docker
```

The first run builds an empty database (about 2 minutes); later runs reuse it. `docker rm -f storefront-payments-tests`
throws it away. Tested with InvenTree 1.7.3 and 1.7.8.
