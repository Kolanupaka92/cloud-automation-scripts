# Author: Sai Kolanupaka
#
# @summary Kernel hardening: no forwarding or redirects, reverse-path filtering, ASLR, ptrace scope.
#
# Hosts that route traffic (gateways, Kubernetes nodes) need ip_forward=1;
# override it per role through security_baseline::sysctl_settings.
class security_baseline::sysctl {
  $defaults = {
    'net.ipv4.ip_forward'                        => 0,
    'net.ipv4.conf.all.send_redirects'           => 0,
    'net.ipv4.conf.default.send_redirects'       => 0,
    'net.ipv4.conf.all.accept_redirects'         => 0,
    'net.ipv4.conf.default.accept_redirects'     => 0,
    'net.ipv6.conf.all.accept_redirects'         => 0,
    'net.ipv4.conf.all.accept_source_route'      => 0,
    'net.ipv4.conf.all.rp_filter'                => 1,
    'net.ipv4.conf.default.rp_filter'            => 1,
    'net.ipv4.conf.all.log_martians'             => 1,
    'net.ipv4.icmp_echo_ignore_broadcasts'       => 1,
    'net.ipv4.tcp_syncookies'                    => 1,
    'kernel.randomize_va_space'                  => 2,
    'kernel.kptr_restrict'                       => 2,
    'kernel.dmesg_restrict'                      => 1,
    'kernel.yama.ptrace_scope'                   => 1,
    'fs.suid_dumpable'                           => 0,
  }
  $settings = $defaults + $security_baseline::sysctl_settings

  file { '/etc/sysctl.d/90-security-baseline.conf':
    ensure  => file,
    owner   => 'root',
    group   => 'root',
    mode    => '0644',
    content => epp('security_baseline/sysctl_baseline.conf.epp', { 'settings' => $settings }),
    notify  => Exec['security_baseline sysctl --system'],
  }

  exec { 'security_baseline sysctl --system':
    command     => '/usr/sbin/sysctl --system',
    refreshonly => true,
  }
}
