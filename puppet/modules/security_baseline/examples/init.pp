# Author: Sai Kolanupaka
#
# Smoke test: puppet apply --noop --modulepath ../.. examples/init.pp
class { 'security_baseline':
  ssh_allow_groups => ['ops', 'breakglass'],
  sysctl_settings  => { 'net.ipv4.ip_forward' => 1 },
}
