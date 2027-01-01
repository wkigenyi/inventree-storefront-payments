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
 "shop": {"enabled": true, "customer": 12}}
```

- `state`: `CONNECTED`, `NOT_CONNECTED` (`removed` when there was a connection before) or `LOCKED`. Only `CONNECTED`
  takes payments.
- `shop`: whether the [public shop](#the-public-shop) is on. Missing before 0.3. `customer` is the one that all its orders
  are for, `null` until the first order.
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

For an online shop where people look, order and pay without signing in. It is off until a superuser switches it on, on the
plugin's page. Without the rest of the settings it is a catalogue to look at; the page says what is missing for orders.

**What is in it:** active, salable parts with the tag `shop` and a sale price in InvenTree's default currency (or in one
InvenTree has an exchange rate for). Templates are left out. The page lists tagged parts that aren't shown, and why.

Under `/plugin/storefront-payments/shop/`. Every address answers `404` while the shop is off, but for the
superusers' two.

| | Who | |
| --- | --- | --- |
| `GET info/` | anyone | `name`, `currency`, `phone`, `email`; `ordering`: whether orders can be placed, and then `areas` (`id`, `name`, `fee`), `pickup` (`place`, or null), `holdMinutes` and `test`: whether payments are only tests; `privacy`: the business's privacy notice, `text` (empty: the shop shows its own) and `at`, when it was changed |
| `GET products/` | anyone | `?search=&category=&sort=name\|price-asc\|price-desc&page=&pageSize=` (24, at most 100); answers `products`, `total`, `page`, `pageCount`, `categories` |
| `GET products/{id}/` | anyone | one product |
| `GET images/{id}/` | anyone | its main image; `?size=small` for 256 pixels |
| `POST quote/` | shop key | what a cart costs with delivery |
| `POST orders/` | shop key | places an order and opens its payment page |
| `GET orders/{token}/` | shop key | an order, for its buyer |
| `POST orders/{token}/pay/` | shop key | `{pay}`: its payment page, or a new one when that ran out |
| `GET`, `PUT settings/` | superuser | `enabled`, `name`, `phone`, `email`, `lowStock`, `address`, `areas` (`name`, `fee`), `pickup`, `pickupPlace`, `emails`, `holdMinutes`, `perVisitor`, `perPhone`, `perShop`, `privacy` (at most 20,000 characters); what isn't sent stays |
| `POST key/` | superuser | makes a new shop key, shown this once; the old one stops working |

```json
{"id": 7, "name": "Coffee", "description": "…", "category": {"id": 2, "name": "Drinks"}, "units": "",
 "image": {"full": "images/7/?v=1f…", "small": "images/7/?v=1f…&size=small"},
 "prices": [{"quantity": 1, "price": 12000}, {"quantity": 10, "price": 11000}], "stock": {"state": "LOW", "left": 3}}
```

- **Nothing else of a part is shown**: no internal number, cost, supplier, location, notes, parameters or exact stock.
  `stock` is `IN_STOCK`, `LOW` with the number left, or `OUT`. Keywords help the search but are not shown.
- **Stock** leaves out what is promised to sales, build and transfer orders, what has expired (unless InvenTree sells expired
  stock), and items with serial numbers, which somebody has to choose.
- **`prices`** hold from their quantity up; below the first one, the first one holds.
- **Images** are relative to `shop/`. JPEG, PNG, WebP and GIF only: an SVG can hold a script.
- **Delay:** changes show within half a minute, images within an hour unless replaced. Switching off works at once.
- **Limit:** 1,200 requests a minute per address. A shop's server should keep what it reads for a minute.

### Orders

The shop's own server places them, never the browser: it sends the **shop key** as `X-Shop-Key`, and with an order the
visitor's own address as `visitor`.

```json
{"checkout": "a random id of 20 to 64 letters, digits, - or _", "visitor": "41.210.1.2",
 "items": [{"product": 7, "quantity": 2}], "area": 1, "line1": "Plot 5", "line2": "", "note": "",
 "name": "Sarah N.", "phone": "0772 123456", "email": "", "total": 29000}
```

- `area: null` is pickup, without an address. `total` is what the buyer agreed to; prices are never taken from the shop.
- `201 {token, reference, pay, detail}`: send the buyer to `pay`. It is null, with the reason in `detail`, when the gateway
  didn't answer; the order can then be paid from its page. The same `checkout` gives the same order, however often it is sent.
- `400 {errors}` by field. `409 {quote}`: a price or the stock changed, or `total` is wrong. `422`: this can't be paid, and
  no order was kept. `429`: too many unpaid orders. `503`: orders can't be placed. `502`: the gateway didn't answer.
- A quote's lines have a `problem` when they can't be bought: `SHORT` with the number `left`, or `GONE`.
- The gateway sends the buyer back to `{shop's address}/orders/{token}`. **Coming back proves nothing**: show the order's
  `state`, for which the gateway is asked. `UNPAID`, `PAYING` (a payment waits for approval), `PART_PAID`, `PAID`, `PREPARING` (in a
  shipment), `PART_SENT`, `SENT`, `DELIVERED` (each shipment has a delivery date), `CANCELLED`, `REFUND` (money came for a cancelled order) or `UNKNOWN` (the gateway doesn't answer).
- `shipments` has what was sent: `sentAt`, `deliveredAt`, `tracking` and `link`, from InvenTree's own shipments. Empty for a
  pickup.
- The order's page shows nothing personal, because its link may be passed on.

What happens in InvenTree:

- **An order takes its stock at once**, by allocating it, oldest first. Two people can't buy the same last item. InvenTree's
  own screens don't wait for the shop, though: staff who allocate the same item in the same instant may still get it too.
- **Unpaid orders are cancelled** after the minutes set, which frees the stock. The gateway is asked first: an order that is
  being paid, or may be paid because the gateway doesn't answer, is kept. So is one with a payment recorded, or that staff
  began to send. InvenTree's background worker does this.
- **Payments are recorded** by the storefront, as for any order. The attempt is on the order's metadata under
  `depot_ledger_mobile_money` before the gateway is asked, in the storefront's own format: the two have to agree on it.
- **Money can still come for a cancelled order**, up to two days later. The storefront shows it, to be given back.
- **Buyers who gave an address get an email** when their order is paid, when a shipment is sent (not for a pickup), and when an
  order is cancelled after it was paid. Never before a payment: anyone can type anyone's address. They go out with
  InvenTree's own mail settings, and replies go to the shop's email. InvenTree keeps a copy of all mail it sends, with the
  address and the order's link: see who may read *Email messages* in its admin. Without a mail server nothing is sent, nor later.
- All orders are for one customer, "Online customer", each with a contact and address of its own. These are deleted 30 days
  after an order was cancelled without a payment, and are kept out of InvenTree's history of changes.

## Development

```sh
sh run-tests.sh       # runs the tests inside an InvenTree container; needs only Docker
```

The first run builds an empty database (about 2 minutes); later runs reuse it. `docker rm -f storefront-payments-tests`
throws it away. Tested with InvenTree 1.7.3 and 1.7.8.
