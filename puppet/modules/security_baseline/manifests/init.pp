# Author: Sai Kolanupaka
#
# @summary CIS-aligned security baseline for Linux hosts, bare metal or virtual.
#
# Every control can be switched off on its own, because the first thing a
# baseline meets in production is the one host that cannot take it. Changes
# are validated before they are applied: sshd only reloads once `sshd -t`
# accepts the new configuration.
#
# @param manage_ssh      SSH daemon hardening drop-in.
# @param manage_sysctl   Kernel network and memory hardening.
# @param manage_auditd   Audit rules for identity, privilege and time changes.
# @param manage_modules  Disable filesystems and protocols the fleet does not use.
# @param manage_files    Ownership and mode of credential and scheduler files.
# @param ssh_allow_groups  Only these groups may log in over SSH; empty allows all.
# @param ssh_settings    Extra or overriding sshd settings.
# @param sysctl_settings Extra or overriding kernel settings.
# @param disabled_modules Kernel modules to block from loading.
#
# @example
#   class { 'security_baseline':
#     ssh_allow_groups => ['ops', 'breakglass'],
#   }
class security_baseline (
  Boolean $manage_ssh = true,
  Boolean $manage_sysctl = true,
  Boolean $manage_auditd = true,
  Boolean $manage_modules = true,
  Boolean $manage_files = true,
  Array[String[1]] $ssh_allow_groups = [],
  Hash[String[1], String] $ssh_settings = {},
  Hash[String[1], Variant[String, Integer]] $sysctl_settings = {},
  Array[String[1]] $disabled_modules = [
    'cramfs', 'freevxfs', 'hfs', 'hfsplus', 'jffs2', 'squashfs', 'udf',
    'usb-storage', 'dccp', 'sctp', 'rds', 'tipc',
  ],
) {
  if $facts['kernel'] != 'Linux' {
    fail("security_baseline supports Linux only, not ${facts['kernel']}")
  }

  if $manage_ssh {
    contain security_baseline::ssh
  }
  if $manage_sysctl {
    contain security_baseline::sysctl
  }
  if $manage_auditd {
    contain security_baseline::auditd
  }
  if $manage_modules {
    contain security_baseline::modules
  }
  if $manage_files {
    contain security_baseline::files
  }
}
