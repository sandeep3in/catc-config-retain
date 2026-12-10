# How to run the script

Download the repository, open a terminal in the folder that download created, and run every command from that folder. There are two runs. The first only reads the old Catalyst Center and writes JSON inside that same folder. The second reads that JSON and programs the new Catalyst Center. Passwords stay in `.env`. They are not written into the JSON.

## Download the repository

The repository is private: https://github.com/sandeep3in/catc-config-retain

Sign in to GitHub with an account that can open that page. Then use either download.

**Download as a zip**

1. Open https://github.com/sandeep3in/catc-config-retain
2. Click **Code**, then **Download ZIP**.
3. Unzip the file. You get a folder named `catc-config-retain-main`. Put that folder wherever you want to keep the script.
4. Open a terminal in that unzipped folder. In File Explorer, click the address bar, type `powershell`, and press Enter. The terminal's current folder is the folder you will run from.

**Or clone with Git**

Pick the parent folder where you want the script to live, then:

```powershell
git clone https://github.com/sandeep3in/catc-config-retain.git
cd catc-config-retain
```

`git clone` creates a folder named `catc-config-retain`. `cd catc-config-retain` moves the terminal into it. Every command below is typed in that folder. The JSON snapshot is created inside it, under `snapshots`.

## Before either run

The terminal must already be inside the downloaded folder (`catc-config-retain` after a clone, or `catc-config-retain-main` after a zip). `requirements.txt` and `.env.example` are in that folder.

1. Install the Python packages once:

```powershell
py -m pip install -r requirements.txt
```

2. Create the local settings file if it is not there yet:

```powershell
copy .env.example .env
```

3. Edit `.env`. For the first run, fill in the old cluster:

- `OLD_CATC_URL`
- `OLD_CATC_USER`
- `OLD_CATC_PASS`
- `OLD_CATC_VER` (`2.3.7.6`, `2.3.7.9`, or `3.1.3.0`; `3.1.6` is accepted and mapped to `3.1.3.0`)
- `OLD_CATC_VERIFY` (`false` only when the lab uses a private certificate)

For the second run, fill in the same fields with the `NEW_CATC_` prefix.

## Step 1. Save the old cluster

This logs in to the old cluster only. It does not change the old cluster or the new one.

To save every site, every IP pool, every discovery job, every fabric site, and every wireless profile the cluster will list:

```powershell
py -m catc_migration.collect --out snapshots/old-catc
```

To choose the San Jose and Denver fabrics, and two wireless profiles:

```powershell
py -m catc_migration.collect --out snapshots/old-catc --site-hierarchy Global/sanjose --site-hierarchy Global/denver --wireless-profile sanjose-1 --wireless-profile denver-1
```

Read that command as four pieces:

1. `py -m catc_migration.collect` reads the old Catalyst Center.
2. `--out snapshots/old-catc` is the folder where the JSON is saved.
3. `--site-hierarchy Global/sanjose` and `--site-hierarchy Global/denver` each name one fabric. Repeat the flag once per fabric. Those two flags write two files:
   - `fabrics\Global__sanjose.json`
   - `fabrics\Global__denver.json`
   A fabric such as Seattle is left out of this snapshot.
4. `--wireless-profile sanjose-1` and `--wireless-profile denver-1` each name one wireless profile. Those two flags write two files:
   - `wireless\sanjose-1.json`
   - `wireless\denver-1.json`

The same run also writes these three files for the entire old cluster, including Seattle, SFO, and every other site:

- `sites.json` — every area, building, and floor
- `ip_pools.json` — the global pool and every site reservation
- `discoveries.json` — every discovery job

“San Jose and Denver” means only those two fabric files and only those two wireless files. Sites, IP pools, and discovery jobs are still saved for the whole cluster.

When it finishes, the last line is `Snapshot kept in snapshots/old-catc`. That folder is inside the repository folder you downloaded, next to `README.md`. Open `snapshots\old-catc` from there.

| File | What was saved |
|---|---|
| `manifest.json` | The list of the other files |
| `sites.json` | Areas, buildings, and floors. Global and floor-plan pictures are not included. |
| `ip_pools.json` | The global pool and each site reservation |
| `discoveries.json` | Discovery jobs. Passwords are removed. |
| `fabrics\Global__sanjose.json` | One fabric site. `/` in the site path becomes `__`. |
| `wireless\sanjose-1.json` | One wireless profile and its SSIDs |

Open `manifest.json` and confirm the file list matches what you asked to save. This folder is not uploaded to GitHub.

## Step 2. Check the plan on the new cluster

Fill in `NEW_CATC_*` in `.env` first. This logs in to the new cluster, reads the JSON, and prints what it would create. It does not change the new cluster.

```powershell
py -m catc_migration.apply --in snapshots/old-catc --dry-run
```

Read the output from top to bottom:

1. **Sites.** A line such as `500 site path(s); 0 missing` means those sites are already on the new cluster.
2. **IP pools.** `(exists)` means that pool is already there. `[dry-run]` means it would be created.
3. **Discoveries.** Each job prints `dry_run`. A later real run skips a job whose name is already on the new cluster and leaves a new job Inactive.
4. **Fabric sites.** `fabric site already exists` means the fabric record is already there. Lines that say `[dry-run] add_layer3` or `add_anycast` are the virtual networks and gateways it would send. On a real run, an object that already exists is left in place.
5. **Wireless.** `(exists)` means that SSID or profile is already there. `[dry-run]` means it would be created.

The last line must be `Dry run only. NEW CatC was not changed.`

## Step 3. Program the new cluster

Run the same command without `--dry-run` only after the plan looks right:

```powershell
py -m catc_migration.apply --in snapshots/old-catc
```

It creates, in this order: the site map, the IP pools, the discovery jobs, the fabric sites, then the wireless profiles. The last line is `Apply finished.`

Two optional flags:

- `--lisp-bgp` builds each fabric as LISP/BGP instead of the control plane stored in the JSON.
- `--attach-env-credentials` creates the CLI, SNMP, and NETCONF credentials from the `DISCOVERY_*` lines in `.env` and attaches them to every discovery job. Uncomment those lines before using this flag. The discovery passwords are not in the JSON.

To run only part of the snapshot, add one or more of `--skip-sites`, `--skip-pools`, `--skip-discoveries`, `--skip-fabrics`, or `--skip-wireless`.

## What still has to be done by hand

The JSON does not contain switches. After the apply, discover the switches on the new cluster, assign each one to a building or floor, and provision it there. A switch id from the old cluster cannot be reused.
