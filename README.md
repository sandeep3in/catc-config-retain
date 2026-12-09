# Retain a Catalyst Center configuration, then program another cluster

This repository has two steps and only two steps.

1. Read the old Catalyst Center and keep that configuration on disk as JSON.
2. Later, read that same JSON and program a new Catalyst Center from it.

Step 2 does not log in to the old cluster. If the old cluster is powered off, the JSON folder is still enough to program the new one. Passwords are never written into the JSON. They stay in a local `.env` file.

Run every command from this folder.

```powershell
py -m pip install -r requirements.txt
copy .env.example .env
```

Fill `OLD_CATC_*` before step 1. Fill `NEW_CATC_*` before step 2. The installed SDK clients are `2.3.7.6`, `2.3.7.9`, and `3.1.3.0`. An appliance version of `3.1.6` or `3.1.6.0` is mapped to the `3.1.3.0` client. Set `OLD_CATC_VERIFY` and `NEW_CATC_VERIFY` to `true` when the appliance certificate is trusted by this machine.

## Step 1 — keep the configuration

This logs in to the old cluster only. It writes a folder of JSON files and does not change either cluster.

```powershell
py -m catc_migration.collect --out snapshots/old-catc
```

`snapshots/old-catc` is the folder you keep. You can copy that folder to another machine. It is gitignored, so a later git commit does not upload the lab configuration.

To keep only some fabric sites, or only named wireless profiles:

```powershell
py -m catc_migration.collect --out snapshots/old-catc --site-hierarchy Global/sanjose --site-hierarchy Global/denver --wireless-profile sanjose-1
```

Omit those flags to keep every fabric site, and every wireless profile the cluster will list.

The folder looks like this:

```
snapshots/old-catc/
  manifest.json          index of the files below
  sites.json             areas, buildings, and floors
  ip_pools.json          global pools and site reservations
  discoveries.json       discovery jobs, with passwords removed
  fabrics/Global__sanjose.json
  wireless/sanjose-1.json
```

What each file holds:

- `sites.json` holds the site map: areas, buildings, and floors such as `Global/sanjose` and `Global/sanjose/BLD10`. Global itself is not included. Floor-plan pictures are not included. Switches are not included.
- `ip_pools.json` holds the large global pools and the smaller reservations given to each site. The reservations remember the site by name (`Global/sanjose`), not by the old cluster's internal id.
- `discoveries.json` holds every discovery job: name, IP range, protocol order, and the names of the credentials. The passwords, enable secrets, and SNMP passphrases are removed before the file is written.
- `fabrics/Global__sanjose.json` holds one fabric site: virtual networks, anycast gateways, transits, authentication, multicast, and the border handoff settings. The file name uses `__` in place of `/`. Denver is a separate file.
- `wireless/sanjose-1.json` holds one wireless network profile and its enterprise SSIDs.

Switch inventory is not part of the retained JSON. A switch's id on the old cluster cannot be reused on the new cluster. Discover the switches on the new cluster after step 2, then assign and provision them there.

## Step 2 — program the new cluster from that JSON

This logs in to the new cluster only. It reads `snapshots/old-catc` and creates the same site map, IP pools, discovery jobs, fabric sites, and wireless profiles.

Look at the plan first. `--dry-run` prints what would be created and does not change the new cluster.

```powershell
py -m catc_migration.apply --in snapshots/old-catc --dry-run
```

When the plan looks right, run it again without `--dry-run`:

```powershell
py -m catc_migration.apply --in snapshots/old-catc
```

The apply order is fixed, because later pieces need the earlier ones:

1. Create the site map from `sites.json`.
2. Create the IP pools from `ip_pools.json` and attach each reservation to the site with the same name.
3. Create the discovery jobs from `discoveries.json` and leave each job Inactive, so discovery does not start running.
4. Create each fabric site from the files in `fabrics/`. The site path, such as `Global/sanjose`, must already exist from step 1 of this apply.
5. Create the wireless profiles and SSIDs from the files in `wireless/`.

Add `--lisp-bgp` when a fabric in the JSON was LISP Pub/Sub and the new cluster should be built as LISP/BGP instead:

```powershell
py -m catc_migration.apply --in snapshots/old-catc --lisp-bgp
```

Discovery passwords are not in the JSON. To create the CLI, SNMP, and NETCONF credentials from `.env` and attach them to every imported job, uncomment the `DISCOVERY_*` lines and add:

```powershell
py -m catc_migration.apply --in snapshots/old-catc --attach-env-credentials
```

A WPA2-Personal SSID whose passphrase was removed from the export needs `WIRELESS_PSK_PASSPHRASE` in `.env`.

To program only part of the snapshot, add one or more of `--skip-sites`, `--skip-pools`, `--skip-discoveries`, `--skip-fabrics`, or `--skip-wireless`.

## What this does not do

- It does not copy floor maps.
- It does not copy switch inventory or push a switch configuration.
- It does not add a switch as a fabric border, control plane, or edge. Those roles need the switch to be discovered, assigned to a building or floor, and provisioned on the new cluster first.
- It does not start discovery. Imported jobs are set Inactive.
