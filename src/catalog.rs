use serde::Deserialize;
use serde_json::{Value, json};
use std::collections::HashMap;
use std::sync::LazyLock;

#[derive(Clone, Deserialize)]
pub struct WeightFile {
    pub name: String,
    pub url: String,
    pub size: u64,
    pub sha256: String,
}

#[derive(Deserialize)]
struct Step {
    models: Vec<String>,
    outputs: Vec<String>,
}

#[derive(Deserialize)]
struct Tier {
    id: String,
    steps: Vec<Step>,
    isolated_steps: Vec<Step>,
    split_steps: Vec<Step>,
}

#[derive(Deserialize)]
pub struct Task {
    pub id: String,
    pub label: String,
    pub default_tier: String,
    pub isolatable: bool,
    pub splittable: bool,
    stems: Vec<String>,
    tiers: Vec<Tier>,
}

#[derive(Deserialize)]
struct Label {
    label: String,
}

#[derive(Deserialize)]
struct Data {
    tasks: Vec<Task>,
    models: HashMap<String, Label>,
    formats: Vec<String>,
    modes: Vec<String>,
    files: HashMap<String, Vec<WeightFile>>,
}

const SOURCE: &str = include_str!("catalog.json");

static DATA: LazyLock<Data> =
    LazyLock::new(|| serde_json::from_str(SOURCE).expect("the embedded catalog is valid"));

pub fn public() -> Value {
    let mut value: Value = serde_json::from_str(SOURCE).expect("the embedded catalog is valid");
    json!({
        "tasks": value["tasks"].take(),
        "models": value["models"].take(),
        "formats": value["formats"].take(),
    })
}

pub fn formats() -> &'static [String] {
    &DATA.formats
}

pub fn modes() -> &'static [String] {
    &DATA.modes
}

pub fn task(id: &str) -> Option<&'static Task> {
    DATA.tasks.iter().find(|task| task.id == id)
}

pub fn models() -> impl Iterator<Item = &'static String> {
    DATA.files.keys()
}

pub fn files(model: &str) -> Option<&'static [WeightFile]> {
    DATA.files.get(model).map(Vec::as_slice)
}

pub fn label(model: &str) -> &'static str {
    DATA.models.get(model).map_or("the model", |m| &m.label)
}

impl Task {
    pub fn has_tier(&self, id: &str) -> bool {
        self.tiers.iter().any(|tier| tier.id == id)
    }

    pub fn stems_for(&self, isolate: bool, lead_back: bool) -> Vec<&str> {
        let mut stems = Vec::new();
        for stem in &self.stems {
            if lead_back && self.splittable && stem == "vocals" {
                stems.extend(["lead", "back"]);
            } else {
                stems.push(stem);
            }
        }
        if isolate && self.isolatable {
            stems.push("instrumental");
        }
        stems
    }

    // the models a job loads, in order; trailing steps that export nothing it asked for are dropped,
    // as catalog.plan does in the engine
    pub fn planned_models(&self, tier: &str, isolate: bool, lead_back: bool, stems: &[String]) -> Vec<&str> {
        let Some(tier) = self.tiers.iter().find(|t| t.id == tier) else {
            return Vec::new();
        };
        let mut steps: &[Step] = if isolate && self.isolatable {
            &tier.isolated_steps
        } else if lead_back && self.splittable {
            &tier.split_steps
        } else {
            &tier.steps
        };
        while let [rest @ .., last] = steps
            && !rest.is_empty()
            && !stems.is_empty()
            && !last.outputs.iter().any(|stem| stems.contains(stem))
        {
            steps = rest;
        }
        let mut models: Vec<&str> = Vec::new();
        for model in steps.iter().flat_map(|step| &step.models) {
            if !models.contains(&model.as_str()) {
                models.push(model);
            }
        }
        models
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn stems(names: &[&str]) -> Vec<String> {
        names.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn trailing_steps_nobody_asked_for_are_not_planned() {
        let vocals = task("vocals").unwrap();
        assert_eq!(vocals.stems_for(false, true), ["lead", "back", "instrumental"]);
        assert_eq!(
            vocals.planned_models("best", false, true, &stems(&["instrumental"])),
            ["leap-xe-voc"]
        );
        assert_eq!(
            vocals.planned_models("best", false, true, &stems(&["lead"])),
            ["leap-xe-voc", "karaoke-anvuew"]
        );
        let dereverb = task("dereverb").unwrap();
        assert_eq!(dereverb.stems_for(true, false), ["dry", "reverb", "instrumental"]);
        assert_eq!(
            dereverb.planned_models("best", true, false, &[])[0],
            "leap-xe-voc"
        );
    }

    #[test]
    fn every_planned_model_has_files() {
        for task in &DATA.tasks {
            for tier in &task.tiers {
                for (isolate, lead_back) in [(false, false), (true, false), (false, true)] {
                    for model in task.planned_models(&tier.id, isolate, lead_back, &[]) {
                        assert!(!files(model).unwrap().is_empty(), "{model}");
                    }
                }
            }
        }
    }

    #[test]
    fn the_page_gets_models_in_catalog_order() {
        let catalog = public();
        let order: Vec<&String> = catalog["models"].as_object().unwrap().keys().collect();
        assert_eq!(order[..2], ["resurrection-voc", "leap-xe-voc"]);
    }
}
