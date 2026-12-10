# tests/test_bridge_retry.rb — standalone bridge auto-recovery tests (P0-9)
#
# Runs on plain Ruby (no SketchUp, no live bridge on a fixed port).
# Loads ONLY the real bridge files under test:
#   extension/cdt_sketchup/bridge/server.rb
#   extension/cdt_sketchup/bridge/client_state.rb
#   extension/cdt_sketchup/bridge/protocol.rb
#   extension/cdt_sketchup/bridge/app_observer.rb
#   extension/cdt_sketchup/kernel/errors.rb
#   extension/cdt_sketchup/kernel/limits.rb
#   extension/cdt_sketchup/kernel/primitives.rb
# plus fakes for the UI timer, the token loader, and a stub SketchUp observer
# base class (the real one only exists inside SketchUp).
#
# Behavior under test:
#   failed start schedules a retry with exponential backoff (1s, 2s, 4s, ...
#   capped at 30s), a retry succeeds once the port is free, stop cancels a
#   pending retry, ensure_running never stacks timers, and the AppObserver
#   delegates model open/activate events to ensure_running.
# Port contention uses real TCPServer binds on ephemeral ports; the bridge
# itself never listens on a fixed port here.
#
# Usage: ruby tests/test_bridge_retry.rb

require "json"
require "securerandom"
require "fileutils"
require "tmpdir"
require "socket"

REPO = File.expand_path("..", __dir__)
BRIDGE_DIR = File.join(REPO, "extension", "cdt_sketchup", "bridge")
KERNEL_DIR = File.join(REPO, "extension", "cdt_sketchup", "kernel")

# Stub the SketchUp observer base class so app_observer.rb takes the same
# inheritance branch it takes inside SketchUp.
module Sketchup
  class AppObserver
  end
end

module CDTSketchUp
  class BridgeServer
  end
end

load File.join(BRIDGE_DIR, "server.rb")
load File.join(BRIDGE_DIR, "client_state.rb")
load File.join(BRIDGE_DIR, "protocol.rb")
load File.join(BRIDGE_DIR, "app_observer.rb")
load File.join(KERNEL_DIR, "errors.rb")
load File.join(KERNEL_DIR, "limits.rb")
load File.join(KERNEL_DIR, "primitives.rb")

# ---- controllable UI timer + token stub (bridge internals call these) ----
module UI
  @timers = {}
  @next_id = 0

  class << self
    attr_reader :timers

    def start_timer(interval, repeat, &block)
      @next_id += 1
      @timers[@next_id] = { interval: interval, repeat: repeat, block: block }
      @next_id
    end

    def stop_timer(id)
      @timers.delete(id)
    end

    def pending_one_shot
      @timers.values.find { |entry| !entry[:repeat] }
    end

    def fire_one_shot
      entry = pending_one_shot
      return false unless entry

      key = @timers.key(entry)
      @timers.delete(key)
      entry[:block].call
      true
    end

    def reset!
      @timers = {}
      @next_id = 0
    end
  end
end

$logs = []
class CDTSketchUp::BridgeServer
  def load_or_create_token
    "t" * 32
  end

  # Keep the real log() (file logging) but also capture messages for asserts.
  alias_method :real_log_for_test, :log
  def log(message)
    $logs << message
    real_log_for_test(message)
  end
end

# ---- tiny harness (no gems) ----
class AssertError < StandardError; end

$passes = 0
$failures = []

def assert(condition, message)
  raise AssertError, message unless condition
end

def check(name)
  UI.reset!
  $logs.clear
  yield
  $passes += 1
  puts "PASS: #{name}"
rescue AssertError => error
  $failures << name
  puts "FAIL: #{name} -- #{error.message}"
rescue StandardError => error
  $failures << name
  puts "ERROR: #{name} -- #{error.class}: #{error.message}"
end

def free_port
  probe = TCPServer.new("127.0.0.1", 0)
  port = probe.addr[1]
  probe.close
  port
end

def retrying?(server)
  server.send(:retrying?)
end

puts "constants: RETRY_BASE_SECONDS=#{CDTSketchUp::BridgeServer::RETRY_BASE_SECONDS} "      "RETRY_MAX_SECONDS=#{CDTSketchUp::BridgeServer::RETRY_MAX_SECONDS}"

check("failed start schedules a 1s one-shot retry and reports retrying") do
  port = free_port
  holder = TCPServer.new("127.0.0.1", port)
  server = CDTSketchUp::BridgeServer.new(port: port)
  begin
    assert(server.start == false, "start must fail while the port is held")
    assert(!server.running?, "bridge must not be running after a failed start")
    assert(retrying?(server), "bridge must report retrying after a failed start")
    assert(server.bridge_status == :retrying, "bridge_status must be :retrying")
    timer = UI.pending_one_shot
    assert(!timer.nil?, "a retry timer must be pending")
    assert(timer[:interval] == 1.0, "first retry delay must be 1.0s, got #{timer[:interval]}")
    assert($logs.any? { |line| line.include?("bridge start failed") }, "start failure must be logged")
  ensure
    server.stop
    holder.close
  end
end

check("backoff doubles 1s, 2s, 4s, 8s, 16s then caps at 30s") do
  port = free_port
  holder = TCPServer.new("127.0.0.1", port)
  server = CDTSketchUp::BridgeServer.new(port: port)
  begin
    server.start
    expected = [2.0, 4.0, 8.0, 16.0, 30.0, 30.0]
    expected.each do |delay|
      assert(UI.fire_one_shot, "a retry timer must be pending to fire")
      timer = UI.pending_one_shot
      assert(!timer.nil?, "a next retry timer must be scheduled")
      assert(timer[:interval] == delay, "expected retry delay #{delay}s, got #{timer[:interval]}")
    end
    assert(retrying?(server), "bridge must still be retrying after repeated failures")
  ensure
    server.stop
    holder.close
  end
end

check("retry succeeds once the port is freed and logs recovery") do
  port = free_port
  holder = TCPServer.new("127.0.0.1", port)
  server = CDTSketchUp::BridgeServer.new(port: port)
  begin
    server.start
    assert(retrying?(server), "bridge must be retrying before the port is freed")
    holder.close
    assert(UI.fire_one_shot, "the retry timer must fire")
    assert(server.running?, "bridge must be running after a successful retry")
    assert(!retrying?(server), "bridge must stop retrying after success")
    assert(server.bridge_status == :running, "bridge_status must be :running")
    assert($logs.any? { |line| line.include?("recovered after 1 retry") },
           "recovery must be logged, got: #{$logs.inspect}")
  ensure
    server.stop
  end
end

check("stop cancels a pending retry and resets the backoff") do
  port = free_port
  holder = TCPServer.new("127.0.0.1", port)
  server = CDTSketchUp::BridgeServer.new(port: port)
  begin
    server.start
    assert(retrying?(server), "bridge must be retrying before stop")
    server.stop
    assert(!retrying?(server), "bridge must not be retrying after stop")
    assert(UI.pending_one_shot.nil?, "no retry timer may survive stop")
    assert(server.bridge_status == :stopped, "bridge_status must be :stopped")
    server.start
    timer = UI.pending_one_shot
    assert(timer && timer[:interval] == 1.0, "backoff must restart at 1.0s after stop")
  ensure
    server.stop
    holder.close
  end
end

check("ensure_running is a no-op when running and never stacks retry timers") do
  port = free_port
  server = CDTSketchUp::BridgeServer.new(port: port)
  begin
    assert(server.start == true, "start must succeed on a free port")
    assert(server.ensure_running == true, "ensure_running must succeed when running")
    assert(UI.timers.size == 1, "only the poll timer may exist when running, got #{UI.timers.size}")
    assert(UI.timers.values.first[:repeat], "the surviving timer must be the repeating poll timer")
    server.stop
    assert(server.ensure_running == true, "ensure_running must start a stopped bridge")
    assert(server.running?, "bridge must be running after ensure_running")
  ensure
    server.stop
  end
  port2 = free_port
  holder = TCPServer.new("127.0.0.1", port2)
  server2 = CDTSketchUp::BridgeServer.new(port: port2)
  begin
    server2.start
    assert(retrying?(server2), "bridge must be retrying before ensure_running")
    assert(server2.ensure_running == false, "ensure_running must report false while a retry is pending")
    one_shots = UI.timers.values.count { |entry| !entry[:repeat] }
    assert(one_shots == 1, "ensure_running must not stack a second retry timer, got #{one_shots}")
  ensure
    server2.stop
    holder.close
  end
end

check("AppObserver delegates model events to ensure_running") do
  assert(CDTSketchUp::BridgeAppObserver.ancestors.include?(Sketchup::AppObserver),
         "observer must inherit Sketchup::AppObserver inside SketchUp")
  calls = []
  fake = Object.new
  fake.define_singleton_method(:ensure_running) { calls << true }
  observer = CDTSketchUp::BridgeAppObserver.new(fake)
  observer.onNewModel(nil)
  observer.onOpenModel(nil)
  observer.onActivateModel(nil)
  assert(calls.size == 3, "all three model events must call ensure_running, got #{calls.size}")
end

check("log appends timestamped lines to the bridge log file") do
  Dir.mktmpdir do |dir|
    log_path = File.join(dir, "bridge.log")
    previous = ENV["CDT_SKETCHUP_BRIDGE_LOG_FILE"]
    ENV["CDT_SKETCHUP_BRIDGE_LOG_FILE"] = log_path
    begin
      server = CDTSketchUp::BridgeServer.new(port: free_port)
      server.send(:log, "hello retry test")
      text = File.read(log_path)
      assert(text.include?("[CDT-SketchUp] hello retry test"), "log file must contain the message")
      assert(text.match?(/\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}/), "log line must start with a timestamp")
    ensure
      ENV["CDT_SKETCHUP_BRIDGE_LOG_FILE"] = previous
    end
  end
end

puts "----"
puts "passes=#{$passes} failures=#{$failures.size}"
if $failures.empty?
  puts "RESULT: GREEN"
else
  puts "RESULT: RED (#{$failures.join(', ')})"
  exit 1
end
