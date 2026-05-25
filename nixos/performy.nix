{ config, pkgs, ... }:

let
  performySource = pkgs.writeText "performy-daemon.py"
    (builtins.readFile ../performy-daemon);

  performy = pkgs.writeShellScriptBin "performy-daemon" ''
    exec ${pkgs.python3}/bin/python3 ${performySource} "$@"
  '';
in
{
  services.power-profiles-daemon.enable = true;

  environment.systemPackages = [
    performy
    config.boot.kernelPackages.cpupower
  ];

  environment.etc."performy.conf".source = ../performy.conf.example;

  systemd.services.performy = {
    description = "Performy power-source performance daemon";
    wantedBy = [ "multi-user.target" ];
    after = [ "power-profiles-daemon.service" ];
    wants = [ "power-profiles-daemon.service" ];

    path = [
      config.boot.kernelPackages.cpupower
      pkgs.power-profiles-daemon
    ];

    serviceConfig = {
      Type = "simple";
      ExecStart = "${performy}/bin/performy-daemon --config /etc/performy.conf";
      Restart = "on-failure";
      RestartSec = "5s";
    };
  };
}
