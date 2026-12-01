# Author: Sai Kolanupaka
#
# @summary Stop unused filesystems and network protocols from loading.
#
# Each module is both blacklisted (not auto-loaded) and given an install
# command that fails, so an explicit modprobe cannot load it either.
class security_baseline::modules {
  file { '/etc/modprobe.d/90-security-baseline.conf':
    ensure  => file,
    owner   => 'root',
    group   => 'root',
    mode    => '0644',
    content => epp('security_baseline/modprobe_baseline.conf.epp', {
      'disabled' => $security_baseline::disabled_modules,
    }),
  }
}
