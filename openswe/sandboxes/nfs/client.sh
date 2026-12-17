#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 2 || ! $1 =~ ^sb-[a-z2-7]{26}\.sandbox\.internal$ || ! $2 =~ ^[a-zA-Z0-9_-]{1,64}$ ]]; then
    echo 'Usage: client.sh sb-<base32-id>.sandbox.internal <source-sandbox-id>' >&2
    exit 2
fi

echo robin-nfs:client_init
home=$(getent passwd "$(id -un)" | cut -d: -f6)

link_home() {
    local path shared backup cache
    for path in .aws .azure .config/gcloud .kube .langsmith; do
        shared=/mnt/user/home/$path
        if [[ -L $shared ]]; then
            echo "Refusing symlink at $shared" >&2
            exit 1
        fi
        mkdir -p "$(dirname "$shared")"
        install -d -m 700 "$shared"
        if [[ $(readlink "$home/$path") != "$shared" ]]; then
            if [[ -e $home/$path || -L $home/$path ]]; then
                backup=$home/.cache/robin/home-backup/$path.$(date +%s%N)
                mkdir -p "$(dirname "$backup")"
                mv -T "$home/$path" "$backup"
            fi
            mkdir -p "$(dirname "$home/$path")"
            ln -s "$shared" "$home/$path"
        fi
    done
    for cache in .azure/commands .azure/logs .azure/telemetry .config/gcloud/logs .kube/cache; do
        path=$home/.cache/robin/home-local/$cache
        mkdir -p "$path"
        if [[ $(readlink "/mnt/user/home/$cache") != "$path" ]]; then
            rm -rf "/mnt/user/home/$cache"
            ln -s "$path" "/mnt/user/home/$cache"
        fi
    done
}

share() {
    echo robin-nfs:prepare_home
    mkdir -p /mnt/user/home
    exec 8>/mnt/user/home/.lock
    echo robin-nfs:home_lock
    flock -w 60 8
    echo robin-nfs:link_home
    link_home
}

exec 9>/run/robin-nfs-client.lock
echo robin-nfs:client_lock
flock 9
echo robin-nfs:check_mount
identifier=/sys/fs/nfs/net/nfs_client/identifier
current=$(<"$identifier")
if [[ -n $current && $current != '(null)' && $current != "$2" ]]; then
    echo 'NFS client already has a different identity' >&2
    exit 1
fi
if findmnt -C -rn -M /mnt/user >/dev/null; then
    if [[ $(findmnt -C -rn -M /mnt/user -t nfs4 -O vers=4.1,rw,lookupcache=none,nosuid,nodev -o SOURCE) == "$1:/" &&
          $current == "$2" ]]; then
        echo robin-nfs:probe_mount
        timeout -k 2 8 stat -f /mnt/user >/dev/null
        share
        exit 0
    fi
    echo 'Unexpected mount at /mnt/user' >&2
    exit 1
fi

echo robin-nfs:prepare_mount
if [[ -L /mnt/user ]]; then
    echo 'Refusing symlink at /mnt/user' >&2
    exit 1
fi
if [[ -d /mnt/user ]]; then
    rmdir /mnt/user
fi
mkdir -p /mnt/user
echo robin-nfs:resolve_filer
address=$(getent ahostsv4 "$1" | awk 'NR == 1 {print $1}')
printf '%s' "$2" >"$identifier"
echo robin-nfs:mount
mount -i -t nfs4 -o "addr=$address,vers=4.1,proto=tcp,port=2049,hard,lookupcache=none,nosuid,nodev" "$1:/" /mnt/user
share
