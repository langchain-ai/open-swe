#!/usr/bin/env bash
set -euo pipefail

state=/run/robin-nfs
install -d -m 700 "$state"
exec 9>"$state/lock"
echo robin-nfs:filer_lock
flock 9

echo robin-nfs:check_volume
if [[ $(findmnt -rn -M /mnt/data -t ext4 -O rw,nosuid,nodev -o FSROOT) != / ||
      $(stat -c %d /mnt/data) == "$(stat -c %d /)" ]]; then
    echo 'Expected a dedicated writable sandbox volume at /mnt/data' >&2
    exit 1
fi

echo robin-nfs:check_tools
if ! grep -qw nfsd /proc/filesystems; then
    echo 'The filer requires a sandbox host with the NFSD guest kernel' >&2
    exit 1
fi
for tool in rpc.nfsd rpc.mountd exportfs nfsdcld; do
    command -v "$tool" >/dev/null || { echo "Filer missing $tool (nfs-kernel-server)" >&2; exit 1; }
done

echo robin-nfs:prepare_server
mountpoint -q /proc/fs/nfsd || mount -t nfsd nfsd /proc/fs/nfsd
mkdir -p /var/lib/nfs/rpc_pipefs
mountpoint -q /var/lib/nfs/rpc_pipefs || mount -t rpc_pipefs rpc_pipefs /var/lib/nfs/rpc_pipefs
if [[ $(</proc/fs/nfsd/threads) == 0 ]]; then
    echo robin-nfs:export_volume
    chown 65534:65534 /mnt/data
    chmod 0700 /mnt/data
    exportfs -i -o rw,sync,insecure,all_squash,anonuid=65534,anongid=65534,fsid=0,no_subtree_check 172.16.0.1:/mnt/data
    echo robin-nfs:start_server
    if ! pgrep -x nfsdcld >/dev/null; then
        nfsdcld -p /var/lib/nfs/rpc_pipefs 9>&-
    fi
    if ! pgrep -x rpc.mountd >/dev/null; then
        rpc.mountd -N 3 9>&-
    fi
    rpc.nfsd -U -N 3 -N 4.0 -N 4.2 -V 4.1 -p 2049 4
fi
echo robin-nfs:verify_export
pgrep -x rpc.mountd >/dev/null
pgrep -x nfsdcld >/dev/null
grep -qw '+4.1' /proc/fs/nfsd/versions
grep -qx 'tcp 2049' /proc/fs/nfsd/portlist
exportfs -s | grep -Eq '^/mnt/data[[:space:]]+172[.]16[.]0[.]1\('
