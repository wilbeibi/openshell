// Keep protocol negotiation, launch credentials and generation binding in OpenShell's
// release libraries. The compute driver supplies only observed Daytona placement.
use anyhow::{Result, ensure};
use openshell_core::extension_protocol::{
    ExtensionFamily, extension_metadata, validate_gateway_metadata,
};
use openshell_core::jwt::SandboxLaunchAuthentication;
use openshell_core::proto::compute::v1::{
    DriverSandbox, GetCapabilitiesRequest, GetCapabilitiesResponse,
};
use openshell_core::resource_admission::{DriverAdmissionConfig, ResourceAdmissionConfig};
use openshell_core::sandbox_env::MainProcessConfig;
use openshell_isolation_interface::contract::{ProvisioningEvidence, ResolvedWorkloadIdentity};
use openshell_sandbox_backend::boundary_protocol::*;
use prost::Message;
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeMap,
    env, fs,
    io::{self, Read, Write},
    path::PathBuf,
};

#[derive(Deserialize, Serialize)]
struct Worker {
    id: String,
    image: String,
    applied_start_id: String,
    deny_all: bool,
    interfaces: Vec<String>,
}

fn main() -> Result<()> {
    let mut bytes = Vec::new();
    io::stdin().read_to_end(&mut bytes)?;
    if env::args().nth(1).as_deref() == Some("capabilities") {
        let peer = GetCapabilitiesRequest::decode(&*bytes)?.gateway;
        let extension = extension_metadata(
            ExtensionFamily::Compute,
            "daytona",
            env!("CARGO_PKG_VERSION"),
            [],
        );
        validate_gateway_metadata(ExtensionFamily::Compute, "daytona", Some(&extension), peer)?;
        let caps = GetCapabilitiesResponse {
            driver_name: "daytona".into(),
            driver_version: env!("CARGO_PKG_VERSION").into(),
            default_image: env::var("DAYTONA_WORKER_IMAGE")?,
            extension: Some(extension),
            resource_admission_policy: DriverAdmissionConfig {
                allow_driver_config: false,
                resource_admission: ResourceAdmissionConfig::default(),
            }
            .acknowledgement(),
            ..Default::default()
        };
        io::stdout().write_all(&caps.encode_to_vec())?;
        return Ok(());
    }
    let dir = env::current_dir()?;
    let worker: Worker = serde_json::from_slice(&fs::read("worker.json")?)?;
    ensure!(
        worker.deny_all && !worker.applied_start_id.is_empty() && worker.interfaces == ["lo"],
        "worker fence incomplete"
    );
    let sandbox = DriverSandbox::decode(&*bytes)?;
    let spec = sandbox
        .spec
        .as_ref()
        .ok_or_else(|| anyhow::anyhow!("missing spec"))?;
    let auth: SandboxLaunchAuthentication = serde_json::from_slice(&spec.launch_authentication)?;
    auth.validate()?;
    let session = auth.supervisor.session_id;
    let generation = auth.supervisor.runtime_generation.to_string();
    let evidence = ProvisioningEvidence::from_enforcement_evidence(
        &generation,
        &serde_json::to_vec(&worker)?,
    )?;
    let identity =
        ResolvedWorkloadIdentity::new(1500, 1500, vec![], "image".into(), worker.image.clone())?;
    let claims = BTreeMap::from([
        ("daytona.sandbox_id".into(), worker.id),
        ("daytona.image_id".into(), worker.image),
    ]);
    let tls = generate_sandbox_tls_material(session)?;
    let guest = PathBuf::from("/.openshell/channel/sandbox");
    let bootstrap = BoundaryConfig {
        boundary_id: sandbox.id.clone(),
        generation: generation.clone(),
        session_id: session,
        session_rotation: auth.supervisor.session_rotation,
        auth_epoch: auth.supervisor.auth_epoch,
        gateway_id: auth.gateway_id,
        verification_keys: auth
            .verification_keys
            .into_iter()
            .map(|k| {
                Ok(GatewayVerificationKey {
                    key_id: k.key_id,
                    public_key_pem: String::from_utf8(k.public_key_pem)?,
                })
            })
            .collect::<Result<_>>()?,
        listener: BoundaryListener::Unix {
            socket_path: guest.join("control.sock"),
            tls: SandboxTlsServerConfig {
                certificate_chain_path: guest.join("server.crt"),
                private_key_path: guest.join("server.key"),
            },
        },
        resource_claims: claims.clone(),
        resource_claim_files: Default::default(),
        workload_identity: identity.clone(),
        provisioning_evidence: evidence.clone(),
        child_env: spec
            .template
            .iter()
            .flat_map(|template| template.environment.iter())
            .chain(spec.environment.iter())
            .filter(|(k, _)| !k.starts_with("OPENSHELL_"))
            .map(|(k, v)| (k.clone(), v.clone()))
            .collect(),
    };
    let descriptor = SandboxRuntimeDescriptor {
        boundary_id: sandbox.id,
        generation,
        session_id: session,
        workload_identity: identity,
        transport: SandboxTransport::Unix {
            socket_path: dir.join("worker.sock"),
        },
        tls: SandboxTlsClientConfig {
            server_name: tls.server_name,
            trust_anchor_pem: tls.trust_anchor_pem,
        },
        host_gateway_ip: None,
        resource_claims: claims,
        provisioning_evidence: evidence,
    };
    fs::write("bootstrap.json", bootstrap.encode()?)?;
    fs::write("server.key", tls.private_key_pem)?;
    fs::write("server.crt", tls.certificate_chain_pem)?;
    fs::write("descriptor.json", descriptor.backend_descriptor()?.payload)?;
    fs::write("auth.json", serde_json::to_vec(&auth.supervisor)?)?;
    fs::write(
        "main.json",
        MainProcessConfig::encode_driver_spec(Some(spec))?,
    )?;
    Ok(())
}
