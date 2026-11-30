require "fileutils"
require "io/console"
require "json"
require "open3"
require "tempfile"
require "yaml"

def create_private(path, contents)
  # A hard link installs the complete file only if the destination is free
  Tempfile.create(".baton-", File.dirname(path)) do |file|
    file.write(contents)
    file.close
    File.link(file.path, path)
  end
end

def service_pid
  info, status = Open3.capture2("brew", "services", "info", "openai/tools/tunnel-client", "--json")
  return unless status.success?
  service = JSON.parse(info).first
  service["pid"] if service && service["running"] && service["registered"]
end

def start_at_login
  abort "Run this on macOS as your login user." unless RUBY_PLATFORM.include?("darwin") && !Process.uid.zero?
  prefix, status = Open3.capture2("brew", "--prefix")
  abort "Homebrew is unavailable." unless status.success?
  client = File.join(prefix.strip, "bin", "tunnel-client")
  destination = File.join(prefix.strip, "etc", "tunnel-client.yaml")
  config_dir = File.expand_path(ENV.fetch("XDG_CONFIG_HOME", "~/.config"))
  source = File.join(config_dir, "tunnel-client", "codex-baton.yaml")
  state = File.join(config_dir, "codex-baton")
  key_file = File.join(state, "tunnel-runtime.key")
  health_file = File.join(state, "tunnel-health.url")

  profile = YAML.safe_load(File.read(source))
  abort "Invalid Baton tunnel profile." unless profile.is_a?(Hash) && profile["control_plane"].is_a?(Hash)
  ref = profile.fetch("control_plane").fetch("api_key")
  if ref == "env:CONTROL_PLANE_API_KEY"
    profile["control_plane"]["api_key"] = "file:#{key_file}"
  elsif !ref.is_a?(String) || !ref.start_with?("file:/")
    abort "Configure an absolute file: runtime key or env:CONTROL_PLANE_API_KEY in the Baton profile."
  end
  # Other tunnels can have their own health listeners on the same Mac
  profile["health"] ||= {}
  profile["health"]["url_file"] = health_file
  if File.symlink?(destination) || (File.exist?(destination) && YAML.safe_load(File.read(destination)) != profile)
    abort "Homebrew already has a different service profile. Review it before switching tunnels."
  end
  FileUtils.mkdir_p(state, mode: 0700)
  dir = File.lstat(state)
  abort "Use an owned, non-writable-by-others Baton config directory." unless
    dir.directory? && dir.uid == Process.uid && (dir.mode & 0022).zero?
  value = ENV.delete("CONTROL_PLANE_API_KEY")
  if ref == "env:CONTROL_PLANE_API_KEY" && !File.exist?(key_file)
    if value.to_s.empty?
      abort "Run this command in your terminal to enter the runtime API key." unless IO.console
      value = IO.console.getpass("Tunnel runtime API key (hidden): ")
    end
    abort "A runtime API key is required." if value.to_s.strip.empty?
    create_private(key_file, value.strip + "\n")
  end
  key = File.lstat(profile.fetch("control_plane").fetch("api_key").delete_prefix("file:"))
  abort "The runtime key must be a private regular file owned by you (chmod 600)." unless
    key.file? && key.uid == Process.uid && (key.mode & 0077).zero?
  create_private(destination, YAML.dump(profile)) unless File.exist?(destination)
  # Doctor binds the health port, which a running service already owns
  unless service_pid
    abort "Service profile validation failed. Run tunnel-client doctor on the service profile." unless
      system(client, "doctor", "--profile-file", destination, out: File::NULL, err: File::NULL)
    abort "Homebrew could not start the login service." unless
      system("brew", "services", "start", "openai/tools/tunnel-client")
  end
  20.times do
    pid = service_pid if File.file?(health_file)
    if pid && system(client, "health", "--url-file", health_file, "--pid", pid.to_s,
                     "--require-control-plane-poll", out: File::NULL, err: File::NULL)
      puts "Baton's tunnel is ready. Homebrew will start it at login."
      return
    end
    sleep 2
  end
  abort "Service requested, readiness unconfirmed. Check brew services info and the tunnel health command."
end

begin
  start_at_login
rescue SystemCallError => error
  abort "Local setup failed (#{error.class}). Check the profile, file permissions and Homebrew installation."
rescue KeyError, Psych::Exception
  abort "The Baton tunnel profile is missing required fields or contains invalid YAML."
rescue JSON::ParserError
  abort "Homebrew returned an unreadable service status. Readiness is unconfirmed."
end
