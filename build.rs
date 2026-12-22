use std::path::Path;

fn main() {
    ceri_build::embed("web");
    ceri_build::resources(ceri_build::Resources {
        icon: Some(Path::new("assets/icon.ico")),
        ..Default::default()
    });
}
