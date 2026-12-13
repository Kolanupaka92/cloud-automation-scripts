# Author: Sai Kolanupaka
#
# @summary Ownership and mode of credential and scheduler files.
#
# The shadow files' group and mode differ by distribution, which is the usual
# reason a copied CIS script "fixes" a Debian host into a broken one.
class security_baseline::files {
  $shadow = $facts['os']['family'] ? {
    'Debian' => { 'group' => 'shadow', 'mode' => '0640' },
    default  => { 'group' => 'root', 'mode' => '0000' },
  }

  file { ['/etc/shadow', '/etc/gshadow']:
    ensure => file,
    owner  => 'root',
    group  => $shadow['group'],
    mode   => $shadow['mode'],
  }

  file { ['/etc/passwd', '/etc/group']:
    ensure => file,
    owner  => 'root',
    group  => 'root',
    mode   => '0644',
  }

  file { '/etc/crontab':
    ensure => file,
    owner  => 'root',
    group  => 'root',
    mode   => '0600',
  }

  file { ['/etc/cron.d', '/etc/cron.daily', '/etc/cron.hourly', '/etc/cron.weekly', '/etc/cron.monthly']:
    ensure => directory,
    owner  => 'root',
    group  => 'root',
    mode   => '0700',
  }
}
