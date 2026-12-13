# Author: Sai Kolanupaka
#
# @summary Audit rules for the changes an investigation asks about first.
#
# Identity files, sudoers, time, kernel modules, privileged commands and the
# audit configuration itself. The rule set is made immutable (-e 2), so
# changing it needs a reboot: an attacker with root cannot quietly switch
# auditing off.
class security_baseline::auditd {
  $package = $facts['os']['family'] ? {
    'Debian' => 'auditd',
    default  => 'audit',
  }

  package { $package:
    ensure => installed,
  }

  file { '/etc/audit/rules.d/90-security-baseline.rules':
    ensure  => file,
    owner   => 'root',
    group   => 'root',
    mode    => '0600',
    content => epp('security_baseline/audit_baseline.rules.epp'),
    require => Package[$package],
    notify  => Exec['security_baseline augenrules --load'],
  }

  exec { 'security_baseline augenrules --load':
    command     => '/usr/sbin/augenrules --load',
    refreshonly => true,
  }

  service { 'auditd':
    ensure  => running,
    enable  => true,
    require => Package[$package],
  }
}
