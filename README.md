# Sauna Pay for Home Assistant

Guests open a link on their phone, choose **time** and **temperature** and see the full price. The amount is **reserved** on their card through Stripe, the heater is switched on, and when they press **SLUK** (or the time is up) only the **minutes used** are charged. The rest is released.

- **Two heaters.** A sauna and infrared panels, each on its own switch. One guest at a time per heater.
- **Price from the electricity price.** A price sensor, the built-in Danish spot price (Energi Data Service, DK1 or DK2) or a fixed price per kWh, plus your markup.
- **No guest accounts.** The guest page needs no Home Assistant login. It is opened by a long random key in the link, which you can replace at any time.
- **Never left on.** The heater counts as on or off only when its own state says so. A heater that cannot be switched off stays occupied, is tried again every 30 seconds, and you get a notification.
- **Admin panel.** History of all sessions with minutes, degrees, measured consumption, amount and Stripe's payment number, and *Match forbrug*, which fits the price to the measured consumption.

Needs Home Assistant **2026.12.1 or newer** and a [Stripe](https://stripe.com) account.

The guest page and the admin panel are in Danish. The settings screens are in Danish and English.

## How it works

1. Copy `custom_components/sauna_pay` to your Home Assistant, restart, and add **Sauna Pay** under **Settings → Devices & services**.
2. Enter your Stripe keys (start with the test keys), then pick the switch and the power in kW for each heater and where the electricity price comes from.
3. Share the guest link, for example as a QR code in the sauna. The service `sauna_pay.show_link` shows it.
4. The guest reserves the price of the chosen time. The heater is switched on once Stripe has confirmed the reservation.
5. At stop the minutes used are charged: every started minute counts, never more than the chosen time. Stripe's smallest amount (2.50 kr.) is charged for a very short use.

`INSTALL_DA.md` has the full guide in Danish: installation, test cards, webhook, going live and how every situation is handled.

## Safety

**Home Assistant cannot switch anything off while it is not running.** A power cut, a crash or an update stops the program that watches the time. The switch or the heater itself must therefore have its **own automatic switch-off** (a timer in the relay, or the heater's built-in maximum time). That timer is the real safeguard. Sauna Pay is the convenience on top of it.

What Sauna Pay does on its own:

- A paid session goes on while Home Assistant restarts and is held against the heater again as soon as Home Assistant is back. Time Home Assistant was away is not charged.
- With **Switch the heat off when Home Assistant shuts down** (off by default) the heat is switched off and the minutes used are charged at every shutdown.
- Disabling or deleting the integration stops every running session the same way.

## Settings

**Settings → Devices & services → Sauna Pay → Configure**

| Setting | What it controls |
| --- | --- |
| Electricity price | A price sensor (kr/kWh; øre/kWh and prices per MWh are converted, other currencies are not used), the built-in spot price, VAT and a fixed addition per kWh, or a fixed price. Tick *The price sensor already includes VAT and taxes* if it does |
| Markup | Percent on top of what the electricity costs you (default 25) |
| Sauna / Infrared | The switch (`switch`, `input_boolean`, `climate`, `fan` or `light`; not a script), power in kW, optional temperature entity, optional highest temperature a guest can choose, optional consumption sensor |
| Maximum time | At most 180 minutes per use |
| Switch the heat off when Home Assistant shuts down | See *Safety* |
| Address guests use | Your external address. With live Stripe keys the link must start with `https://` |
| Webhook secret | Optional, recommended: the heater also starts if the guest closes the page right after paying, and a reservation is given up after 3 refused cards |
| Seller: name, address, e-mail, phone, CVR, age limit, VAT registered | Once name, address, e-mail and phone are filled in, the guest page links to terms and privacy notes before paying and shows a receipt at the end. The texts are examples, not legal advice |

**⋮ → Reconfigure** changes the Stripe keys.

## Entities

- **Sauna / Infrarød** (sensor): free, paying or running, with minutes and amount so far.
- **Sluk sauna / Sluk infrarød** (button): stops the session and charges the minutes used, or releases a reservation that is not paid. Administrators only.
- **Åben for gæster** (switch): off means no new reservations. A running session goes on.
- **Nyt gæstelink** (button): makes a new link. The old one stops working at once; a guest who is in the sauna can still switch off. Administrators only.
- **Strømpris brugt til prisen** (sensor): the price the guest prices are built on, and where it comes from.
- **Link til gæster** (sensor): disabled by default, because every login can read a sensor.

## Services

- `sauna_pay.stop`: stop a heater and charge the minutes used (administrators only).
- `sauna_pay.show_link`: show the guest link as a notification (administrators only).

## Payments

Card data never touches Home Assistant: the card is entered in Stripe's own form. Home Assistant only asks Stripe to reserve, charge or release. A charge that fails is tried again with longer and longer breaks, and you get a notification if it keeps failing. Refunds are made in the Stripe Dashboard; the admin panel shows Stripe's payment number for every session. Switch on **Radar** in Stripe so that stolen cards are refused.
