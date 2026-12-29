# InvenTree storefront payments

An InvenTree plugin that keeps a storefront's connection to the payment gateway in InvenTree. New details are tested end
to end before they are used, so a connection that is saved is one that works.

It needs a gateway with `GET /api/v1/capabilities` and `GET /api/v1/webhooks/{id}`, and a storefront that reads its
connection from here (see [What the storefront does](#what-the-storefront-does)).

## Set up

1. Install it: in InvenTree under **Plugins**, or put its Git address in `plugins.txt`. Activate it.
2. In the system settings, switch on **Enable URL integration**. Restart InvenTree and its worker.
3. Set InvenTree's **default currency** to the one you sell in. UGX has to be added to **Supported currencies** first.
4. Create a user for the storefront, not a superuser, in a group with these rights: sales orders (view, add, change,
   delete) and stock (view, change). Give it an API token, and set that as the storefront's InvenTree token.
5. At the gateway, set the merchant's webhook URL to `https://<storefront>/api/sales/payments/webhook`.
6. As a superuser, open `/plugin/storefront-payments/` on the InvenTree server, enter the details and choose
   **Test and save**.

InvenTree has to be reached over https, or on the local network. Behind a proxy, set `INVENTREE_USE_X_FORWARDED_PROTO`
so that InvenTree knows it is.

## What is tested

In this order; the first failure stops the rest, and nothing is changed: the gateway accepts the key; it is TEST or LIVE as
chosen; the gateway takes InvenTree's default currency; there is a way to pay; the storefront's user has its rights; the
storefront reads this very connection; the gateway's webhook URL is this storefront; a real test webhook arrives and its
signature is right.

## Safety

- The details are encrypted (Fernet) with a key derived from InvenTree's `SECRET_KEY`. A database backup alone doesn't
  reveal them. If `SECRET_KEY` changes, enter them again.
- Only superusers set the connection up. InvenTree's own settings API can't change it, for staff or superusers.
- The secrets are given only to the storefront's user, with an API token, over https. People see the last four characters.
- A value changed in the database can't be opened. The state is then `LOCKED`, and the storefront must not take payments.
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
| `GET connection/` | the storefront's user, with a token | see below |
| `DELETE connection/` | superuser | removes it: payments are off |

## What the storefront does

It asks `GET connection/` with its own token:

```json
{"state": "CONNECTED", "removed": false,
 "connection": {"id": "…", "gatewayUrl": "https://pay.example.com", "apiKey": "mk_…", "webhookSecret": "whsec_…",
                "storefrontUrl": "https://shop.example.com", "accountName": "", "merchantCode": "shop", "environment": "TEST"},
 "candidate": null}
```

- `state`: `CONNECTED`, `NOT_CONNECTED` (`removed` when someone removed it) or `LOCKED`. Only `CONNECTED` takes payments.
  `403` with JSON: this user is not the storefront's.
- **A redirect, or a page in place of JSON:** ask InvenTree's `GET /api/plugins/storefront-payments/` with the same token.
  `404`: never installed. `active: false`: switched off, so no payments, and never simulated ones. `active: true`:
  InvenTree is still catching up; use the last connection read and try again.
- `candidate` is there while new details are tested, for at most two minutes: `{"id", "webhookSecret", "expiresAt"}`.
- **`webhook.test` events:** while there is a candidate, check them with the **candidate's secret only**. The current
  secret must not pass, or a wrong new one would go unnoticed. Read it fresh, not from a cache.
- **All other events:** the connection's secret only, never the candidate's.
- **`POST /api/sales/payments/connection-check[/<accountName>]`**, body `{"id", "nonce"}`: read `connection/` fresh, find
  the candidate or connection with that `id`, and answer `200` with
  `{"proof": hex(HMAC-SHA256(its webhookSecret, "connection-check:" + id + ":" + nonce))}`. Otherwise `503`.

## Development

```sh
sh run-tests.sh       # runs the tests inside an InvenTree container; needs only Docker
```

The first run builds an empty database (about 2 minutes); later runs reuse it. `docker rm -f storefront-payments-tests`
throws it away. Tested with InvenTree 1.7.3.
