"""Keeps asking Oracle Cloud for one Always Free Ampere A1 server (every free size, every availability domain)
until one is created, then records it in found.json. The logs are public: they show sizes, domains, Oracle's
error code and message (OCIDs blanked) and yes/no setup checks, never keys or IDs."""
import json, os, re, sys, time
import oci

cfg = {"user": os.environ["OCI_USER"], "fingerprint": os.environ["OCI_FINGERPRINT"], "tenancy": os.environ["OCI_TENANCY"],
       "region": os.environ["OCI_REGION"], "key_content": os.environ["OCI_KEY"]}
T, NO_RETRY = cfg["tenancy"], oci.retry.NoneRetryStrategy()
IMAGE, SUBNET = os.environ["IMAGE_ID"].strip(), os.environ["SUBNET_ID"].strip()
SHAPE = "VM.Standard.A1.Flex"
compute = oci.core.ComputeClient(cfg)
identity = oci.identity.IdentityClient(cfg)

def clean(s):
    return re.sub(r"ocid1\.[\w.\-]+", "ocid1...", str(s or ""))[:300]

def done(info):
    with open("found.json", "w") as f: json.dump(info, f, indent=1)
    print("CREATED", info["size"], info["ad"])
    sys.exit(0)

def check(label, fn):
    try: print(f"check {label}: {fn()}", flush=True)
    except oci.exceptions.ServiceError as e: print(f"check {label}: {e.status} {e.code} {clean(e.message)}", flush=True)
    except Exception as e: print(f"check {label}: {type(e).__name__} {clean(e)}", flush=True)

# never make a second server: stop if an A1 server already exists
live = [i for i in compute.list_instances(T, retry_strategy=NO_RETRY).data
        if i.shape == SHAPE and i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
if live: done({"id": live[0].id, "size": "existing", "ad": live[0].availability_domain[-4:]})

ads = [a.name for a in identity.list_availability_domains(T, retry_strategy=NO_RETRY).data]

# setup checks (yes/no facts only), so a wrong image, subnet, region or limit shows up instead of hiding behind a 500
def region_check():
    subs = identity.list_region_subscriptions(T).data
    home = [s for s in subs if s.is_home_region]
    return f"this is the home region: {'yes' if home and cfg['region'] in (home[0].region_name, home[0].region_key) else 'NO (Always Free A1 only works in the home region)'}"
def image_check():
    im = compute.get_image(IMAGE).data
    shapes = [e.shape for e in compute.list_image_shape_compatibility_entries(IMAGE).data]
    return (f"'{im.display_name}' {im.lifecycle_state}, Oracle platform image: {'yes' if im.compartment_id is None else 'no'}, "
            f"accepts {SHAPE}: {'yes' if SHAPE in shapes else 'NO'}, found in this region: yes")
def subnet_check():
    sn = oci.core.VirtualNetworkClient(cfg).get_subnet(SUBNET).data
    return (f"{sn.lifecycle_state}, regional (all domains): {'yes' if sn.availability_domain is None else 'NO, only ' + sn.availability_domain[-4:]}, "
            f"public IPs allowed: {'NO' if sn.prohibit_public_ip_on_vnic else 'yes'}, in root compartment: {'yes' if sn.compartment_id == T else 'no'}")
def limit_check():
    lim = oci.limits.LimitsClient(cfg)
    out = []
    for name in ("standard-a1-core-count", "standard-a1-memory-count"):
        for ad in ads:
            a = lim.get_resource_availability("compute", name, T, availability_domain=ad).data
            out.append(f"{name.split('-')[2]} {ad[-4:]} used {a.used} free {a.available}")
    return ", ".join(out)
def storage_check():
    bs = oci.core.BlockstorageClient(cfg)
    gb = sum(v.size_in_gbs for ad in ads for v in bs.list_boot_volumes(availability_domain=ad, compartment_id=T).data
             if v.lifecycle_state not in ("TERMINATED", "TERMINATING"))
    gb += sum(v.size_in_gbs for v in bs.list_volumes(compartment_id=T).data if v.lifecycle_state not in ("TERMINATED", "TERMINATING"))
    return f"{gb} GB of block/boot storage already used (free total is 200 GB; this server needs 100)"
check("region", region_check)
check("image", image_check)
check("subnet", subnet_check)
check("A1 limits", limit_check)
check("storage", storage_check)

# smallest first: 1 OCPU/6 GB lands far more often (and an A1 server can be resized up to 4/24 later), so it is
# asked for in every domain every round; the bigger sizes get one round in four
RUN_SECONDS = int(os.environ.get("RUN_SECONDS", "1500"))
deadline = time.time() + RUN_SECONDS
gap, tries, rnd = 25, 0, 0  # seconds between requests: Oracle answers 429 (per tenant) when they come faster
while time.time() < deadline:
    sizes = [(1, 6)] + ([(2, 12), (4, 24)] if rnd % 4 == 3 else [])
    rnd += 1
    for o, m in sizes:
        for ad in ads:
            if time.time() > deadline: break
            tries += 1
            try:
                r = compute.launch_instance(oci.core.models.LaunchInstanceDetails(
                    availability_domain=ad, compartment_id=T, display_name="saxon", shape=SHAPE,
                    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=o, memory_in_gbs=m),
                    source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=IMAGE, boot_volume_size_in_gbs=100),
                    create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=SUBNET, assign_public_ip=True),
                    metadata={"ssh_authorized_keys": os.environ["SSH_PUBKEY"].strip()}), retry_strategy=NO_RETRY)
                done({"id": r.data.id, "size": f"{o}/{m}", "ad": ad[-4:]})
            except oci.exceptions.ServiceError as e:
                # Oracle lets a tenant through about once per 25s: slow down on 429, step back toward 25s otherwise
                gap = min(60, int(gap * 1.5)) if e.status == 429 else max(25, gap - 4)
                print(f"{o} OCPU/{m} GB {ad[-4:]}: {e.status} {e.code} {clean(e.message)} (next in {gap}s)", flush=True)
            except Exception as e:  # network blips must not end the run
                print(f"{o} OCPU/{m} GB {ad[-4:]}: {type(e).__name__} {clean(e)}", flush=True)
            time.sleep(gap)
print(f"{tries} requests this run")
print("no capacity this run")
