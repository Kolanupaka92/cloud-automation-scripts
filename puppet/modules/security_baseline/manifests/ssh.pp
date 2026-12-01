# Author: Sai Kolanupaka
#
# @summary SSH daemon hardening, as a drop-in so the distribution's file stays untouched.
#
# Needs an sshd_config that includes /etc/ssh/sshd_config.d/*.conf, which is
# the default on RHEL 9 and Ubuntu 22.04 and later.
class security_baseline::ssh {
  $defaults = {
    'PermitRootLogin'         => 'no',
    'PasswordAuthentication'  => 'no',
    'KbdInteractiveAuthentication' => 'no',
    'PermitEmptyPasswords'    => 'no',
    'X11Forwarding'           => 'no',
    'AllowTcpForwarding'      => 'no',
    'MaxAuthTries'            => '4',
    'LoginGraceTime'          => '60',
    'ClientAliveInterval'     => '300',
    'ClientAliveCountMax'     => '3',
    'LogLevel'                => 'VERBOSE',
    'Ciphers'                 => 'aes256-gcm@openssh.com,chacha20-poly1305@openssh.com,aes256-ctr',
    'MACs'                    => 'hmac-sha2-512-etm@openssh.com,hmac-sha2-256-etm@openssh.com',
    'KexAlgorithms'           => 'curve25519-sha256,curve25519-sha256@libssh.org,diffie-hellman-group16-sha512',
  }
  $groups = $security_baseline::ssh_allow_groups.empty ? {
    true    => {},
    default => { 'AllowGroups' => join($security_baseline::ssh_allow_groups, ' ') },
  }
  $settings = $defaults + $groups + $security_baseline::ssh_settings

  $service = $facts['os']['family'] ? {
    'Debian' => 'ssh',
    default  => 'sshd',
  }

  file { '/etc/ssh/sshd_config.d/50-security-baseline.conf':
    ensure  => file,
    owner   => 'root',
    group   => 'root',
    mode    => '0600',
    content => epp('security_baseline/sshd_baseline.conf.epp', { 'settings' => $settings }),
    notify  => Exec['security_baseline sshd -t'],
  }

  # A bad drop-in must never reach a reload: that is how a fleet locks itself out.
  exec { 'security_baseline sshd -t':
    command     => '/usr/sbin/sshd -t',
    refreshonly => true,
    notify      => Service[$service],
  }

  service { $service:
    ensure => running,
    enable => true,
  }
}
