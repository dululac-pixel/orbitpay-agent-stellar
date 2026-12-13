#![no_std]
//! ReceiptVault — on-chain anti-replay registry for OrbitPay.
//!
//! OrbitPay's gateway issues a `challenge_id` (16 hex chars, also used as
//! the Stellar payment memo) for every unpaid HTTP 402 request and keeps
//! the redeemed set in memory. That set dies with the process and is not
//! shared between gateway replicas. ReceiptVault moves the redeemed set
//! on-chain: the gateway (admin) records each redeemed challenge here,
//! and a challenge can be recorded exactly once, ever.
//!
//! - `init(admin)` — one-time setup; `admin` is the gateway identity.
//! - `redeem(challenge_id, payer) -> bool` — admin-only (`require_auth`).
//!   Returns `true` the first time a challenge is recorded, `false` if it
//!   was already redeemed (replay attempt; state unchanged).
//! - `is_redeemed(challenge_id) -> bool` — public read.
//! - `count() -> u64` — number of redeemed challenges.
//! - `payer_of(challenge_id) -> Option<Address>` — who paid, if redeemed.
//! - `admin() -> Address` — current admin/gateway.

use soroban_sdk::{contract, contractimpl, contracttype, symbol_short, Address, Env, String};

#[contracttype]
#[derive(Clone)]
enum DataKey {
    Admin,
    Count,
    // challenge_id -> payer
    Redeemed(String),
}

// ~30 days of ledgers (5s/ledger), extended on every write/read-touch.
const TTL_THRESHOLD: u32 = 100_000;
const TTL_EXTEND_TO: u32 = 518_400;

#[contract]
pub struct ReceiptVault;

#[contractimpl]
impl ReceiptVault {
    /// One-time initialization. Panics if already initialized.
    /// Call immediately after deploy (same identity that will be admin).
    pub fn init(env: Env, admin: Address) {
        if env.storage().instance().has(&DataKey::Admin) {
            panic!("already initialized");
        }
        admin.require_auth();
        env.storage().instance().set(&DataKey::Admin, &admin);
        env.storage().instance().set(&DataKey::Count, &0u64);
        env.storage()
            .instance()
            .extend_ttl(TTL_THRESHOLD, TTL_EXTEND_TO);
    }

    /// Record `challenge_id` as redeemed by `payer`.
    /// Only the admin (OrbitPay gateway) may call this.
    /// Returns true on first redemption, false on replay.
    pub fn redeem(env: Env, challenge_id: String, payer: Address) -> bool {
        let admin: Address = env
            .storage()
            .instance()
            .get(&DataKey::Admin)
            .expect("not initialized");
        admin.require_auth();

        let key = DataKey::Redeemed(challenge_id.clone());
        if env.storage().persistent().has(&key) {
            return false; // replay: already redeemed, change nothing
        }
        env.storage().persistent().set(&key, &payer);
        env.storage()
            .persistent()
            .extend_ttl(&key, TTL_THRESHOLD, TTL_EXTEND_TO);

        let count: u64 = env.storage().instance().get(&DataKey::Count).unwrap_or(0);
        env.storage().instance().set(&DataKey::Count, &(count + 1));
        env.storage()
            .instance()
            .extend_ttl(TTL_THRESHOLD, TTL_EXTEND_TO);

        env.events()
            .publish((symbol_short!("redeemed"), challenge_id), payer);
        true
    }

    /// True if `challenge_id` has already been redeemed.
    pub fn is_redeemed(env: Env, challenge_id: String) -> bool {
        env.storage()
            .persistent()
            .has(&DataKey::Redeemed(challenge_id))
    }

    /// Payer recorded for `challenge_id`, if redeemed.
    pub fn payer_of(env: Env, challenge_id: String) -> Option<Address> {
        env.storage()
            .persistent()
            .get(&DataKey::Redeemed(challenge_id))
    }

    /// Total number of redeemed challenges.
    pub fn count(env: Env) -> u64 {
        env.storage().instance().get(&DataKey::Count).unwrap_or(0)
    }

    /// The admin (gateway) address.
    pub fn admin(env: Env) -> Address {
        env.storage()
            .instance()
            .get(&DataKey::Admin)
            .expect("not initialized")
    }
}

mod test;
