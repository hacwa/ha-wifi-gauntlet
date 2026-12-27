# WiFi Gauntlet

Guests join your open WiFi, get no internet, and have to win it. The app runs the
game and tells UniFi to let each winner online for a set time.

| Run | Trials | Reward |
| --- | --- | --- |
| Dial-up | 2, then a house question | 2 hours |
| Broadband | 3, then a house question | 1 day |
| Fibre | 4 on hard, then 2 house questions | 3 days |

You can change every reward. Three mistakes ends a run and starts a lockout.

## Set it up

### 1. UniFi: guest network

1. Create a separate network (VLAN) for guests.
2. Create a WiFi network on it, with security set to **Open** and
   **Hotspot > Captive Portal** turned on. If **Enhanced Open** is offered, try it: it
   encrypts the connection without a password, but some older devices can't join.

### 2. UniFi: API key

Go to **UniFi Network > Integrations** and choose **Create New API Key**.

### 3. This app

In the **Configuration** tab, fill in the UniFi address, the API key, the guest WiFi
name and at least one house question. Save, start the app, then open its panel. All
three setup lines should be good.

Until there is a house question or the rotating code is on, nobody can get online.

### 4. UniFi: send guests here

1. Give Home Assistant a fixed IP address.
2. Go to **UniFi Network > Clients > Hotspot > Landing Page**. Under
   **Authentication Methods**, choose **External Portal Server** and enter Home
   Assistant's IP address.
3. If there is a **Pre-Authorization Access** list, add Home Assistant's IP address.
4. Add a firewall rule from the guest (Hotspot) zone to Home Assistant's IP address,
   **TCP port 80 only**. Don't open port 8123 or anything else.

### 5. Test it

1. Join with your phone and check that websites don't load before you play.
2. Check that `http://<home-assistant-ip>:8123` doesn't load from the guest WiFi.
3. Win, then check you're online.
4. In the panel, use **End session** and check you're cut off.

## Good house questions

Use things that can't be seen from the street or guessed: a word on a note under the
kettle, the last word on a certain page of a certain book. Avoid colours and small numbers.

## The rotating code

This is the strongest option, because an old guest can't pass the answer on. The code is
in the app's panel and in `sensor.wifi_gauntlet_code`, which you can put on any dashboard.
The previous code also works, so nobody is caught out as it changes.

## What it does and doesn't protect against

It stops neighbours and passers-by using your internet. An open network can't stop someone
with the right tools from watching unencrypted traffic, or from copying a winner's device
address. For that you need a WiFi password as well.

## If something goes wrong

- **The app won't start:** something else on Home Assistant is probably using port 80.
- **The game never opens:** check step 4, especially the firewall rule. Then open
  `http://neverssl.com` on the phone to trigger it.
- **"The network can't see your device yet":** check the UniFi site name.
- **"This device is on the normal WiFi":** the WiFi network isn't set as a Hotspot.
- **Home Assistant is off:** new guests can't get online. Guests who already won stay on.
