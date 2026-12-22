pub mod context_and_tether;
pub mod gmail;
pub mod hyprland;
pub mod search_and_apps;
pub mod system_control;
pub mod workspace;

use crate::tools::registry::ToolRegistry;

pub fn register_desktop_tools(registry: &ToolRegistry) {
    hyprland::register(registry);
    system_control::register(registry);
    search_and_apps::register(registry);
    workspace::register(registry);
    context_and_tether::register(registry);
    gmail::register(registry);
}
