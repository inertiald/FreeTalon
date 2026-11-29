#!/bin/bash
# FreeTalon M6 — apply the mode flag (compute|desktop) to this node.
# DESIGN.md §7. Idempotent. Run by the mode watcher when /etc/freetalon/mode
# changes, or by hand:  apply-mode.sh [compute|desktop]
# With no argument it applies whatever the flag file currently says.
#
#   desktop : install Budgie + LightDM if absent (via seeker7 apt proxy),
#             enable the display manager, default target = graphical.
#   compute : default target = multi-user, display manager disabled, and
#             the desktop packages purged (the exact set installed by the
#             desktop layer, recorded in desktop-packages.txt) so compute
#             stays lean.
set -u
exec >>/var/log/freetalon-apply-mode.log 2>&1
echo "=== apply-mode $(date -Is) ==="

FT_ETC=/etc/freetalon
FT_VAR=/var/lib/freetalon
PKG_LIST="$FT_VAR/desktop-packages.txt"
APT_PROXY="http://10.40.0.1:3142"
MODE="${1:-$(cat "$FT_ETC/mode" 2>/dev/null || echo compute)}"
echo "$MODE" > "$FT_ETC/mode"

case "$MODE" in
  desktop)
    if ! dpkg -s budgie-desktop >/dev/null 2>&1; then
      export DEBIAN_FRONTEND=noninteractive
      before=$(dpkg-query -W -f='${Package}\n' | sort)
      if apt-get -o Acquire::http::Proxy="$APT_PROXY" update -qq && \
         apt-get -o Acquire::http::Proxy="$APT_PROXY" install -y -qq \
           budgie-desktop lightdm; then
        after=$(dpkg-query -W -f='${Package}\n' | sort)
        comm -13 <(echo "$before") <(echo "$after") > "$PKG_LIST"
        echo "desktop layer installed; $(wc -l < "$PKG_LIST") packages recorded"
      else
        echo "desktop install failed (proxy unreachable?); flag set, layer deferred"
        exit 0
      fi
    fi
    systemctl enable lightdm.service 2>/dev/null || true
    systemctl set-default graphical.target
    systemctl start lightdm.service 2>/dev/null || true
    echo "mode applied: desktop (graphical target, LightDM on)"
    ;;
  compute)
    systemctl set-default multi-user.target
    systemctl disable --now lightdm.service 2>/dev/null || true
    if [ -s "$PKG_LIST" ]; then
      export DEBIAN_FRONTEND=noninteractive
      # Purge exactly what the desktop layer added — nothing else.
      xargs -r apt-get purge -y -qq < "$PKG_LIST" || true
      apt-get autoremove -y -qq || true
      : > "$PKG_LIST"
      echo "desktop layer purged"
    fi
    echo "mode applied: compute (multi-user target, no display manager)"
    ;;
  *)
    echo "unknown mode '$MODE' — expected compute or desktop; flag reset to compute"
    echo "compute" > "$FT_ETC/mode"
    exit 1
    ;;
esac
