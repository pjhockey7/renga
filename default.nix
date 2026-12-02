{ pkgs ? import <nixpkgs> { } }:

pkgs.mkShell {
  packages = [
    (pkgs.python3.withPackages (ps: with ps; [
      anthropic
      google-genai
      tomli-w
    ]))
  ];
}
