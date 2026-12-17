@tool
extends EditorPlugin
## Registers the FreerunReplay autoload while the addon is enabled.

const AUTOLOAD_NAME := "FreerunReplay"
const AUTOLOAD_PATH := "res://addons/freerun/freerun_replay.gd"


func _enable_plugin() -> void:
	add_autoload_singleton(AUTOLOAD_NAME, AUTOLOAD_PATH)


func _disable_plugin() -> void:
	remove_autoload_singleton(AUTOLOAD_NAME)
